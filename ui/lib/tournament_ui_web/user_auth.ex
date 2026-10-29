defmodule TournamentUiWeb.UserAuth do
  @moduledoc "Loads and revalidates the token-free OIDC browser scope."

  use TournamentUiWeb, :verified_routes
  import Phoenix.Controller
  import Plug.Conn
  alias TournamentUi.Accounts.Scope

  def fetch_current_scope(conn, _opts) do
    case Scope.from_session(get_session(conn, :oidc_principal)) do
      {:ok, scope} -> assign(conn, :current_scope, scope)
      {:error, _} -> conn |> delete_session(:oidc_principal) |> assign(:current_scope, nil)
    end
  end

  def require_authenticated_user(%{assigns: %{current_scope: %Scope{}}} = conn, _opts), do: conn

  def require_authenticated_user(conn, _opts) do
    if get_format(conn) == "json" do
      conn |> send_resp(:unauthorized, "authentication required") |> halt()
    else
      conn
      |> put_flash(:error, "Sign in to continue.")
      |> redirect(to: ~p"/auth/login?#{[return_to: safe_return_to(conn)]}")
      |> halt()
    end
  end

  def on_mount(:require_authenticated, _params, session, socket) do
    principal = session["oidc_principal"] || session[:oidc_principal]

    case Scope.from_session(principal) do
      {:ok, scope} ->
        {:cont,
         socket
         |> Phoenix.Component.assign(:current_scope, scope)
         |> Phoenix.Component.assign(:oidc_principal, principal)
         |> Phoenix.LiveView.attach_hook(
           :require_fresh_oidc_session_params,
           :handle_params,
           &revalidate_params/3
         )
         |> Phoenix.LiveView.attach_hook(
           :require_fresh_oidc_session_events,
           :handle_event,
           &revalidate_event/3
         )
         |> Phoenix.LiveView.attach_hook(
           :require_fresh_oidc_session_info,
           :handle_info,
           &revalidate_info/2
         )}

      {:error, _} ->
        {:halt, Phoenix.LiveView.redirect(socket, to: ~p"/auth/login")}
    end
  end

  defp revalidate_params(_params, _uri, socket), do: revalidate(socket)
  defp revalidate_event(_event, _params, socket), do: revalidate(socket)
  defp revalidate_info(_message, socket), do: revalidate(socket)

  defp revalidate(socket) do
    case Scope.from_session(socket.assigns.oidc_principal) do
      {:ok, scope} -> {:cont, Phoenix.Component.assign(socket, :current_scope, scope)}
      {:error, _} -> {:halt, Phoenix.LiveView.redirect(socket, to: ~p"/auth/login")}
    end
  end

  defp safe_return_to(%{method: "GET"} = conn) do
    query = if conn.query_string == "", do: "", else: "?" <> conn.query_string
    conn.request_path <> query
  end

  defp safe_return_to(_conn), do: "/"
end
