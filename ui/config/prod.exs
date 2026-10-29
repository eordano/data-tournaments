import Config

config :tournament_ui, :secure_session_cookie, true

config :tournament_ui, TournamentUiWeb.Endpoint,
  cache_static_manifest: "priv/static/cache_manifest.json"

config :tournament_ui, TournamentUiWeb.Endpoint,
  force_ssl: [
    rewrite_on: [:x_forwarded_proto],
    exclude: [
      hosts: ["localhost", "127.0.0.1"]
    ]
  ]

config :logger, level: :info
