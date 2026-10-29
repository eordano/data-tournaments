defmodule TournamentUiWeb.OidcController do
  use TournamentUiWeb, :controller

  alias TournamentUi.Accounts.Scope
  alias TournamentUi.Oidc

  @flow_ttl_seconds 300

  def login(conn, %{"prompt" => _} = params) do
    render(conn, :sign_in, return_to: local_return_to(params["return_to"]))
  end

  def login(conn, params) do
    return_to = local_return_to(params["return_to"])
    redirect_uri = url(~p"/auth/callback")

    case Oidc.authorize_url(redirect_uri) do
      {:ok, %{url: authorization_url, session_params: session_params}} ->
        flow = %{
          "session_params" => session_params,
          "return_to" => return_to,
          "expires_at" => System.system_time(:second) + @flow_ttl_seconds
        }

        conn
        |> configure_session(renew: true)
        |> put_session(:oidc_flow, flow)
        |> redirect(external: authorization_url)

      {:error, _reason} ->
        conn |> put_status(:service_unavailable) |> text("OIDC login is temporarily unavailable")
    end
  end

  def callback(conn, params) do
    flow = get_session(conn, :oidc_flow)
    conn = delete_session(conn, :oidc_flow)

    with {:ok, session_params, return_to} <- valid_flow(flow),
         {:ok, scope} <- Oidc.callback(url(~p"/auth/callback"), params, session_params) do
      conn
      |> clear_session()
      |> clear_flash()
      |> configure_session(renew: true)
      |> put_session(:oidc_principal, Scope.to_session(scope))
      |> redirect(to: return_to)
    else
      {:error, _reason} ->
        conn
        |> clear_session()
        |> configure_session(renew: true)
        |> put_flash(:error, "Sign-in could not be verified. Please try again.")
        |> redirect(to: ~p"/auth/login?prompt=1")
    end
  end

  def logout(conn, _params) do
    return_uri = url(~p"/auth/login?prompt=1")

    conn
    |> clear_session()
    |> configure_session(renew: true)
    |> redirect(external: Oidc.logout_url(return_uri))
  end

  defp valid_flow(%{"session_params" => params, "return_to" => return_to, "expires_at" => exp})
       when is_map(params) and is_binary(return_to) and is_integer(exp) do
    if exp > System.system_time(:second),
      do: {:ok, params, local_return_to(return_to)},
      else: {:error, "OIDC login flow expired"}
  end

  defp valid_flow(_), do: {:error, "OIDC login flow is missing"}

  defp local_return_to(path) when is_binary(path) and byte_size(path) <= 2048 do
    uri = URI.parse(path)

    if String.starts_with?(path, "/") and not String.starts_with?(path, "//") and
         not String.contains?(path, ["\\", "\r", "\n"]) and uri.scheme == nil and
         uri.host == nil and uri.userinfo == nil do
      path
    else
      "/"
    end
  end

  defp local_return_to(_), do: "/"
end
