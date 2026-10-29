defmodule TournamentUi.Oidc do
  @moduledoc "A fixed-profile OIDC client: confidential code flow, S256 PKCE, nonce, and RS256."

  alias Assent.Strategy.OIDC
  alias TournamentUi.Accounts.Scope

  @spec authorize_url(binary()) :: {:ok, map()} | {:error, term()}
  def authorize_url(redirect_uri) do
    nonce = random_url_token(32)

    config(redirect_uri, nonce: nonce)
    |> OIDC.authorize_url()
  end

  @spec callback(binary(), map(), map()) :: {:ok, Scope.t()} | {:error, term()}
  def callback(redirect_uri, params, session_params) when is_map(session_params) do
    nonce = Map.get(session_params, :nonce) || Map.get(session_params, "nonce")
    session_params = atomize_session_params(session_params)

    with true <- is_binary(nonce) || {:error, "OIDC nonce is missing"},
         oidc_config = config(redirect_uri, nonce: nonce, session_params: session_params),
         {:ok, result} <- OIDC.callback(oidc_config, params),
         {:ok, id_token} <- fetch_id_token(result),
         {:ok, %{claims: claims}} <- OIDC.validate_id_token(oidc_config, id_token),
         {:ok, scope} <- Scope.from_verified_claims(claims) do
      {:ok, scope}
    else
      {:error, _reason} = error -> error
      _ -> {:error, "OIDC provider returned an invalid response"}
    end
  end

  def callback(_, _, _), do: {:error, "invalid OIDC login flow"}

  defp fetch_id_token(%{token: %{"id_token" => id_token}}) when is_binary(id_token),
    do: {:ok, id_token}

  defp fetch_id_token(_), do: {:error, "OIDC provider response has no ID token"}

  def logout_url(return_uri) do
    oidc = settings()

    case Keyword.get(oidc, :end_session_endpoint) do
      endpoint when is_binary(endpoint) ->
        endpoint <>
          "?" <>
          URI.encode_query(%{
            "client_id" => oidc[:client_id],
            "post_logout_redirect_uri" => return_uri
          })

      _ ->
        return_uri
    end
  end

  defp config(redirect_uri, extra) do
    oidc = settings()

    [
      base_url: Keyword.fetch!(oidc, :issuer),
      client_id: Keyword.fetch!(oidc, :client_id),
      client_secret: Keyword.fetch!(oidc, :client_secret),
      client_authentication_method: "client_secret_basic",
      redirect_uri: redirect_uri,
      code_verifier: true,
      state: true,
      nonce: Keyword.fetch!(extra, :nonce),
      authorization_params: [scope: "profile email"],
      id_token_signed_response_alg: "RS256",
      id_token_ttl_seconds: 600,
      http_adapter:
        {TournamentUi.Oidc.ReqAdapter,
         [issuer: Keyword.fetch!(oidc, :issuer)] ++
           Keyword.get(oidc, :http_adapter_options, [])},
      jwt_adapter: Assent.JWTAdapter.JOSE,
      json_library: Jason
    ]
    |> Keyword.merge(Keyword.take(extra, [:session_params]))
  end

  defp settings, do: Application.fetch_env!(:tournament_ui, :oidc)

  defp atomize_session_params(params) do
    for key <- [:state, :code_verifier, :code_challenge, :code_challenge_method, :nonce],
        value = Map.get(params, key) || Map.get(params, Atom.to_string(key)),
        is_binary(value),
        into: %{},
        do: {key, value}
  end

  defp random_url_token(bytes),
    do: bytes |> :crypto.strong_rand_bytes() |> Base.url_encode64(padding: false)
end
