defmodule TournamentUi.MockOidc do
  @moduledoc "Local development OIDC provider. Never compiled into production releases."
  use Agent
  import Plug.Conn

  @issuer "https://mock-oidc.invalid/realms/master"
  @client "local-preview"
  @secret "local-preview-only"

  def start_link(_opts) do
    Agent.start_link(fn -> %{key: JOSE.JWK.generate_key({:rsa, 2048}), codes: %{}} end,
      name: __MODULE__
    )
  end

  def init(opts), do: opts

  def call(conn, _opts) do
    conn = fetch_query_params(conn)

    case {conn.method, conn.request_path} do
      {"GET", "/realms/master/.well-known/openid-configuration"} ->
        json(conn, 200, %{
          issuer: @issuer,
          authorization_endpoint: origin() <> "/dev/oidc/authorize",
          token_endpoint: @issuer <> "/token",
          jwks_uri: @issuer <> "/certs",
          token_endpoint_auth_methods_supported: ["client_secret_basic"],
          id_token_signing_alg_values_supported: ["RS256"]
        })

      {"GET", "/dev/oidc/authorize"} ->
        authorize(conn)

      {"POST", "/realms/master/token"} ->
        exchange(conn)

      {"GET", "/realms/master/certs"} ->
        key = Agent.get(__MODULE__, & &1.key)
        {_, public} = key |> JOSE.JWK.to_public() |> JOSE.JWK.to_map()
        json(conn, 200, %{keys: [Map.merge(public, %{"kid" => "local", "alg" => "RS256"})]})

      _ ->
        send_resp(conn, 404, "Not found")
    end
  end

  defp authorize(conn) do
    p = conn.query_params

    if p["client_id"] == @client and p["redirect_uri"] == origin() <> "/auth/callback" and
         p["response_type"] == "code" and p["code_challenge_method"] == "S256" and
         Enum.all?(
           ["state", "nonce", "code_challenge"],
           &(is_binary(p[&1]) and byte_size(p[&1]) > 0)
         ) do
      code = Base.url_encode64(:crypto.strong_rand_bytes(32), padding: false)
      now = System.system_time(:second)

      Agent.update(__MODULE__, fn s ->
        codes = Map.reject(s.codes, fn {_, entry} -> entry.expires <= now end)
        %{s | codes: Map.put(codes, code, %{params: p, expires: now + 60})}
      end)

      conn
      |> put_resp_header(
        "location",
        p["redirect_uri"] <> "?" <> URI.encode_query(%{code: code, state: p["state"]})
      )
      |> send_resp(302, "Signing in as Mock developer (local preview)")
    else
      json(conn, 400, %{error: "invalid_request"})
    end
  end

  defp exchange(conn) do
    {:ok, body, conn} = read_body(conn, length: 16_384)
    p = URI.decode_query(body)
    auth = "Basic " <> Base.encode64(@client <> ":" <> @secret)

    if get_req_header(conn, "authorization") == [auth] do
      entry =
        Agent.get_and_update(__MODULE__, fn s ->
          {entry, codes} = Map.pop(s.codes, p["code"])
          {entry, %{s | codes: codes}}
        end)

      verifier = p["code_verifier"] || ""
      challenge = :crypto.hash(:sha256, verifier) |> Base.url_encode64(padding: false)

      if entry && entry.expires > System.system_time(:second) &&
           p["grant_type"] == "authorization_code" &&
           p["redirect_uri"] == entry.params["redirect_uri"] &&
           challenge == entry.params["code_challenge"] do
        now = System.system_time(:second)

        claims = %{
          "iss" => @issuer,
          "aud" => @client,
          "sub" => "mock-developer",
          "name" => "Mock developer (local preview)",
          "iat" => now,
          "exp" => now + 300,
          "nonce" => entry.params["nonce"]
        }

        key = Agent.get(__MODULE__, & &1.key)

        {_, token} =
          key
          |> JOSE.JWT.sign(%{"alg" => "RS256", "kid" => "local"}, claims)
          |> JOSE.JWS.compact()

        json(conn, 200, %{
          access_token: "mock-access",
          token_type: "Bearer",
          expires_in: 300,
          id_token: token
        })
      else
        json(conn, 400, %{error: "invalid_grant"})
      end
    else
      json(conn, 401, %{error: "invalid_client"})
    end
  end

  defp origin, do: Application.fetch_env!(:tournament_ui, :mock_oidc_origin)

  defp json(conn, status, value) do
    conn
    |> put_resp_content_type("application/json")
    |> put_resp_header("cache-control", "no-store")
    |> send_resp(status, Jason.encode!(value))
  end
end
