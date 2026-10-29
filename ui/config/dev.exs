import Config

config :tournament_ui, TournamentUiWeb.Endpoint,
  http: [
    ip:
      if System.get_env("PHX_LISTEN_ALL") in ["1", "true"] do
        {0, 0, 0, 0}
      else
        {127, 0, 0, 1}
      end,
    port: String.to_integer(System.get_env("PORT", "4000"))
  ],
  check_origin: false,
  code_reloader: true,
  debug_errors: true,
  secret_key_base: "bqRJanbGWIcjW+Vf35Dllc67BKGSTFnMgczYyv05WiCxqV0gdMXJR6n1zMzKPURu",
  watchers:
    if(System.get_env("DT_MOCK_OIDC") == "1",
      do: [],
      else: [
        esbuild: {Esbuild, :install_and_run, [:tournament_ui, ~w(--sourcemap=inline --watch)]},
        tailwind: {Tailwind, :install_and_run, [:tournament_ui, ~w(--watch)]}
      ]
    )

# The native macOS watcher binary (mac_listener) is not packaged in the Nix
# dev shell, so the default file_system backend can never start and browsers
# log "live reload backend not running" every ~10s. Poll instead: slightly
# laggier, works everywhere.
config :phoenix_live_reload,
  backend: :fs_poll,
  backend_opts: [interval: 1_000]

config :tournament_ui, TournamentUiWeb.Endpoint,
  live_reload: [
    web_console_logger: true,
    patterns: [
      ~r"priv/static/(?!uploads/).*\.(js|css|png|jpeg|jpg|gif|svg)$",
      ~r"lib/tournament_ui_web/router\.ex$",
      ~r"lib/tournament_ui_web/(controllers|live|components)/.*\.(ex|heex)$"
    ]
  ]

config :tournament_ui, dev_routes: true

config :logger, :default_formatter, format: "[$level] $message\n"

config :phoenix, :stacktrace_depth, 20

config :phoenix, :plug_init_mode, :runtime

config :phoenix_live_view,
  debug_heex_annotations: true,
  debug_attributes: true,
  enable_expensive_runtime_checks: true

# Explicit, loopback-only preview authentication. No real account is used.
if System.get_env("DT_MOCK_OIDC") == "1" do
  port = String.to_integer(System.get_env("PORT", "4174"))
  origin = "http://localhost:#{port}"
  config :tournament_ui, :mock_oidc, true
  config :tournament_ui, :mock_oidc_origin, origin

  config :tournament_ui, TournamentUiWeb.Endpoint,
    http: [ip: {127, 0, 0, 1}, port: port],
    url: [host: "localhost", port: port],
    watchers: []

  config :tournament_ui, :oidc,
    issuer: "https://mock-oidc.invalid/realms/master",
    client_id: "local-preview",
    client_secret: "local-preview-only",
    session_ttl_seconds: 3600,
    end_session_endpoint: nil,
    legacy_actor_mappings: %{},
    http_adapter_options: [plug: TournamentUi.MockOidc]
end
