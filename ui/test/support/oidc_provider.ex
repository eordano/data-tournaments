defmodule TournamentUi.TestOidcProvider do
  @moduledoc false
  @behaviour Plug

  import Plug.Conn

  @impl true
  def init(opts), do: opts

  @impl true
  def call(conn, _opts) do
    config = Application.fetch_env!(:tournament_ui, :oidc_test_provider)
    issuer = config.issuer

    case {conn.method, conn.request_path} do
      {"GET", path} when path == "/realms/master/.well-known/openid-configuration" ->
        json(conn, %{
          "issuer" => issuer,
          "authorization_endpoint" => issuer <> "/protocol/openid-connect/auth",
          "token_endpoint" => issuer <> "/protocol/openid-connect/token",
          "jwks_uri" => issuer <> "/protocol/openid-connect/certs",
          "end_session_endpoint" => issuer <> "/protocol/openid-connect/logout",
          "token_endpoint_auth_methods_supported" => ["client_secret_basic"],
          "id_token_signing_alg_values_supported" => ["RS256"],
          "code_challenge_methods_supported" => ["S256"]
        })

      {"POST", path} when path == "/realms/master/protocol/openid-connect/token" ->
        {:ok, body, conn} = read_body(conn)

        send(config.test_pid, {
          :oidc_token_request,
          get_req_header(conn, "authorization"),
          URI.decode_query(body)
        })

        json(conn, %{
          "access_token" => "access-secret-from-provider",
          "refresh_token" => "refresh-secret-from-provider",
          "token_type" => "Bearer",
          "expires_in" => 300,
          "id_token" => signed_id_token(config)
        })

      {"GET", path} when path == "/realms/master/protocol/openid-connect/certs" ->
        {_, public_key} = config.jwk |> JOSE.JWK.to_public() |> JOSE.JWK.to_map()

        json(conn, %{
          "keys" => [
            Map.merge(public_key, %{"kid" => "test-key", "alg" => "RS256", "use" => "sig"})
          ]
        })

      _ ->
        send_resp(conn, 404, "not found")
    end
  end

  defp signed_id_token(%{alg: "HS256"} = config) do
    sign(JOSE.JWK.from_oct(config.client_secret), "HS256", config.claims, "symmetric")
  end

  defp signed_id_token(config) do
    signing_jwk = Map.get(config, :signing_jwk, config.jwk)
    token_kid = Map.get(config, :token_kid, "test-key")
    sign(signing_jwk, "RS256", config.claims, token_kid)
  end

  defp sign(jwk, alg, claims, kid) do
    {_, token} =
      jwk
      |> JOSE.JWT.sign(%{"alg" => alg, "kid" => kid}, claims)
      |> JOSE.JWS.compact()

    token
  end

  defp json(conn, value) do
    conn
    |> put_resp_content_type("application/json")
    |> send_resp(200, Jason.encode!(value))
  end
end
