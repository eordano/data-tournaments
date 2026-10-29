defmodule TournamentUi.MockOidcTest do
  use ExUnit.Case, async: false
  alias TournamentUi.{MockOidc, Oidc}

  setup do
    old = Application.fetch_env!(:tournament_ui, :oidc)
    Application.put_env(:tournament_ui, :mock_oidc_origin, "http://localhost:4174")

    Application.put_env(:tournament_ui, :oidc,
      issuer: "https://mock-oidc.invalid/realms/master",
      client_id: "local-preview",
      client_secret: "local-preview-only",
      session_ttl_seconds: 3600,
      http_adapter_options: [plug: MockOidc]
    )

    on_exit(fn ->
      Application.put_env(:tournament_ui, :oidc, old)
      Application.delete_env(:tournament_ui, :mock_oidc_origin)
    end)

    start_supervised!(MockOidc)
    :ok
  end

  test "real client completes mock signed-token flow and cannot reuse the code" do
    callback = "http://localhost:4174/auth/callback"
    {:ok, result} = Oidc.authorize_url(callback)
    conn = Plug.Test.conn(:get, result.url) |> MockOidc.call([])
    assert conn.status == 302
    [location] = Plug.Conn.get_resp_header(conn, "location")
    params = location |> URI.parse() |> Map.fetch!(:query) |> URI.decode_query()
    assert {:ok, scope} = Oidc.callback(callback, params, result.session_params)
    assert scope.display_name == "Mock developer (local preview)"
    assert scope.subject == "mock-developer"
    assert {:error, _} = Oidc.callback(callback, params, result.session_params)
  end

  test "rejects external callback and invalid PKCE verifier" do
    callback = "http://localhost:4174/auth/callback"
    {:ok, result} = Oidc.authorize_url(callback)
    uri = URI.parse(result.url)
    params = URI.decode_query(uri.query)

    bad_url =
      URI.to_string(%{
        uri
        | query:
            URI.encode_query(Map.put(params, "redirect_uri", "https://example.com/auth/callback"))
      })

    assert (Plug.Test.conn(:get, bad_url) |> MockOidc.call([])).status == 400
    conn = Plug.Test.conn(:get, result.url) |> MockOidc.call([])
    [location] = Plug.Conn.get_resp_header(conn, "location")
    callback_params = location |> URI.parse() |> Map.fetch!(:query) |> URI.decode_query()

    assert {:error, _} =
             Oidc.callback(
               callback,
               callback_params,
               Map.put(result.session_params, :code_verifier, "wrong")
             )
  end
end
