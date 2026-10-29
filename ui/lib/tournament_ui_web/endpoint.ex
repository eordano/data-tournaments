defmodule TournamentUiWeb.Endpoint do
  use Phoenix.Endpoint, otp_app: :tournament_ui

  @session_options [
    store: :cookie,
    key: "_tournament_ui_key",
    signing_salt: "l4F/5S4e",
    encryption_salt: "R4d6C8mHq2sYp9Vx",
    same_site: "Lax",
    http_only: true,
    secure: Application.compile_env(:tournament_ui, :secure_session_cookie, false),
    max_age: 43_200
  ]

  socket "/live", Phoenix.LiveView.Socket,
    websocket: [connect_info: [session: @session_options]],
    longpoll: [connect_info: [session: @session_options]]

  plug Plug.Static,
    at: "/",
    from: :tournament_ui,
    gzip: not code_reloading?,
    only: TournamentUiWeb.static_paths(),
    raise_on_missing_only: code_reloading?

  if code_reloading? do
    socket "/phoenix/live_reload/socket", Phoenix.LiveReloader.Socket
    plug Phoenix.LiveReloader
    plug Phoenix.CodeReloader
  end

  plug Plug.RequestId
  plug Plug.Telemetry, event_prefix: [:phoenix, :endpoint]

  plug Plug.Parsers,
    parsers: [:urlencoded, :multipart, :json],
    pass: ["*/*"],
    json_decoder: Phoenix.json_library()

  plug Plug.MethodOverride
  plug Plug.Head
  plug Plug.Session, @session_options
  plug TournamentUiWeb.Router
end
