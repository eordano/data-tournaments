defmodule TournamentUiWeb.HealthController do
  use TournamentUiWeb, :controller

  def show(conn, _params), do: json(conn, %{status: "ok"})
end
