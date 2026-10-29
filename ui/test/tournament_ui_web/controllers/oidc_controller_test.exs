defmodule TournamentUiWeb.OidcControllerTest do
  use TournamentUiWeb.ConnCase, async: false

  @moduletag :unauthenticated

  setup do
    oidc = Application.fetch_env!(:tournament_ui, :oidc)
    provider = Application.get_env(:tournament_ui, :oidc_test_provider)
    jwk = JOSE.JWK.generate_key({:rsa, 2048})

    Application.put_env(
      :tournament_ui,
      :oidc,
      Keyword.put(oidc, :http_adapter_options, plug: TournamentUi.TestOidcProvider)
    )

    Application.put_env(:tournament_ui, :oidc_test_provider, %{
      issuer: oidc[:issuer],
      test_pid: self(),
      jwk: jwk,
      alg: "RS256",
      client_secret: oidc[:client_secret],
      claims: %{}
    })

    on_exit(fn ->
      Application.put_env(:tournament_ui, :oidc, oidc)

      if provider,
        do: Application.put_env(:tournament_ui, :oidc_test_provider, provider),
        else: Application.delete_env(:tournament_ui, :oidc_test_provider)
    end)

    :ok
  end

  test "login creates random state, nonce, and S256 PKCE and preserves only local return paths",
       %{
         conn: conn
       } do
    first = get(conn, "/auth/login?return_to=/campaigns/js-sdk-toolchain")
    first_flow = get_session(first, :oidc_flow)
    query = first |> redirected_to() |> URI.parse() |> Map.fetch!(:query) |> URI.decode_query()

    assert query["response_type"] == "code"
    assert query["scope"] == "openid profile email"
    assert query["code_challenge_method"] == "S256"
    assert is_binary(query["state"])
    assert is_binary(query["nonce"])
    assert byte_size(first_flow["session_params"].code_verifier) >= 128
    assert first_flow["session_params"].nonce == query["nonce"]
    assert first_flow["return_to"] == "/campaigns/js-sdk-toolchain"

    second = get(Phoenix.ConnTest.build_conn(), "/auth/login?return_to=//evil.test")
    second_flow = get_session(second, :oidc_flow)

    refute second_flow["session_params"].state == first_flow["session_params"].state
    refute second_flow["session_params"].nonce == first_flow["session_params"].nonce
    assert second_flow["return_to"] == "/"
  end

  test "callback verifies OIDC and establishes a 12-hour token-free local session", %{
    conn: conn
  } do
    unauthenticated = get(conn, "/projects")
    login = unauthenticated |> recycle() |> get("/auth/login?return_to=/campaigns")
    flow = get_session(login, :oidc_flow)
    now = System.system_time(:second)

    configure_claims(flow, %{
      "iss" => oidc()[:issuer],
      "sub" => "test:alice",
      "aud" => oidc()[:client_id],
      "iat" => now,
      "exp" => now + 300,
      "nonce" => flow["session_params"].nonce,
      "name" => "Alice",
      "email" => "alice@example.test"
    })

    callback =
      login
      |> recycle()
      |> get("/auth/callback", %{
        "code" => "one-time-code",
        "state" => flow["session_params"].state
      })

    assert redirected_to(callback) == "/campaigns"
    assert Phoenix.Flash.get(callback.assigns.flash, :error) == nil
    principal = get_session(callback, :oidc_principal)
    assert principal["actor_id"] == "alice"
    assert principal["expires_at"] in (now + 43_199)..(now + 43_201)

    assert MapSet.new(Map.keys(principal)) ==
             MapSet.new(~w(actor_id issuer subject display_name email identity_source expires_at))

    assert get_session(callback, :oidc_flow) == nil
    refute Map.has_key?(principal, "access_token")
    refute Map.has_key?(principal, "refresh_token")
    refute Map.has_key?(principal, "id_token")

    cookie = callback |> get_resp_header("set-cookie") |> Enum.join()
    refute cookie =~ "access-secret-from-provider"
    refute cookie =~ "refresh-secret-from-provider"

    assert_receive {:oidc_token_request, [authorization], token_params}

    assert authorization ==
             "Basic " <> Base.encode64("#{oidc()[:client_id]}:#{oidc()[:client_secret]}")

    assert token_params["code_verifier"] == flow["session_params"].code_verifier
  end

  test "the signed-out landing shows a sign-in button and starts no flow", %{conn: conn} do
    landing = get(conn, "/auth/login?prompt=1&return_to=/campaigns")
    html = html_response(landing, 200)

    assert html =~ "Sign in with single sign-on"
    assert html =~ "/auth/login?return_to=%2Fcampaigns"
    assert get_session(landing, :oidc_flow) == nil
  end

  test "mismatched state is refused before token exchange and consumes the flow", %{conn: conn} do
    login = get(conn, "/auth/login")
    flow = get_session(login, :oidc_flow)
    configure_valid_claims(flow)

    callback =
      login
      |> recycle()
      |> get("/auth/callback", %{"code" => "code", "state" => "attacker-state"})

    assert redirected_to(callback) == "/auth/login?prompt=1"
    assert get_session(callback, :oidc_principal) == nil
    assert get_session(callback, :oidc_flow) == nil
    refute_receive {:oidc_token_request, _, _}
  end

  test "mismatched nonce and non-RS256 tokens are refused", %{conn: conn} do
    for failure <- [:nonce, :algorithm] do
      login = get(recycle(conn), "/auth/login")
      flow = get_session(login, :oidc_flow)
      now = System.system_time(:second)

      configure_claims(
        flow,
        %{
          "iss" => oidc()[:issuer],
          "sub" => "test:alice",
          "aud" => oidc()[:client_id],
          "iat" => now,
          "exp" => now + 300,
          "nonce" => if(failure == :nonce, do: "wrong-nonce", else: flow["session_params"].nonce)
        },
        if(failure == :algorithm, do: "HS256", else: "RS256")
      )

      callback =
        login
        |> recycle()
        |> get("/auth/callback", %{"code" => "code", "state" => flow["session_params"].state})

      assert redirected_to(callback) == "/auth/login?prompt=1"
      assert get_session(callback, :oidc_principal) == nil
    end
  end

  test "tokens with a wrong signature or unknown key id are refused", %{conn: conn} do
    for failure <- [:signature, :unknown_kid] do
      login = get(recycle(conn), "/auth/login")
      flow = get_session(login, :oidc_flow)
      configure_valid_claims(flow)

      configured =
        Application.fetch_env!(:tournament_ui, :oidc_test_provider)
        |> Map.drop([:signing_jwk, :token_kid])

      adversarial =
        case failure do
          :signature ->
            Map.put(configured, :signing_jwk, JOSE.JWK.generate_key({:rsa, 2048}))

          :unknown_kid ->
            Map.put(configured, :token_kid, "unknown-key")
        end

      Application.put_env(:tournament_ui, :oidc_test_provider, adversarial)

      callback =
        login
        |> recycle()
        |> get("/auth/callback", %{
          "code" => "code",
          "state" => flow["session_params"].state
        })

      assert redirected_to(callback) == "/auth/login?prompt=1"
      assert get_session(callback, :oidc_principal) == nil
    end
  end

  test "logout is CSRF-protected and clears the local session", %{conn: conn} do
    protected_conn = put_private(conn, :plug_skip_csrf_protection, false)

    assert_raise Plug.CSRFProtection.InvalidCSRFTokenError, fn ->
      delete(protected_conn, "/auth/logout")
    end

    csrf = Plug.CSRFProtection.get_csrf_token()
    csrf_state = Plug.CSRFProtection.dump_state()

    logged_out =
      protected_conn
      |> Plug.Test.init_test_session(%{"_csrf_token" => csrf_state})
      |> put_req_header("x-csrf-token", csrf)
      |> delete("/auth/logout")

    assert get_session(logged_out, :oidc_principal) == nil
    assert URI.parse(redirected_to(logged_out)).host == "oidc.test"
  end

  defp configure_valid_claims(flow) do
    now = System.system_time(:second)

    configure_claims(flow, %{
      "iss" => oidc()[:issuer],
      "sub" => "test:alice",
      "aud" => oidc()[:client_id],
      "iat" => now,
      "exp" => now + 300,
      "nonce" => flow["session_params"].nonce
    })
  end

  defp configure_claims(_flow, claims, alg \\ "RS256") do
    provider = Application.fetch_env!(:tournament_ui, :oidc_test_provider)

    Application.put_env(:tournament_ui, :oidc_test_provider, %{
      provider
      | claims: claims,
        alg: alg
    })
  end

  defp oidc, do: Application.fetch_env!(:tournament_ui, :oidc)
end
