import Config

config :tournament_ui,
  generators: [timestamp_type: :utc_datetime]

config :tournament_ui, :oidc,
  issuer: "https://auth.example.com/realms/master",
  client_id: "data-tournaments",
  client_secret: "development-only-not-a-real-secret",
  session_ttl_seconds: 43_200,
  end_session_endpoint:
    "https://auth.example.com/realms/master/protocol/openid-connect/logout",
  legacy_actor_mappings: %{}

config :tournament_ui, :secure_session_cookie, false

# Release-workflow client used to deliver approval/rejection Signals
# (TournamentUi.Approvals). Deployments whose system python3 lacks the
# temporalio package MUST override this (or set DT_RELEASE_CLIENT_CMD,
# which wins verbatim at runtime) to point at the venv python, e.g.
# "spikes/temporal-unity-release/.venv/bin/python -m bin.release_workflow.client".
config :tournament_ui,
  release_client_cmd: "python3 -m bin.release_workflow.client"

config :tournament_ui, TournamentUiWeb.Endpoint,
  url: [host: "localhost"],
  adapter: Bandit.PhoenixAdapter,
  render_errors: [
    formats: [html: TournamentUiWeb.ErrorHTML, json: TournamentUiWeb.ErrorJSON],
    layout: false
  ],
  pubsub_server: TournamentUi.PubSub,
  live_view: [signing_salt: "LJ+R29Mw"]

config :esbuild,
  version: "0.25.4",
  tournament_ui: [
    args:
      ~w(js/app.js --bundle --target=es2022 --outdir=../priv/static/assets/js --external:/fonts/* --external:/images/* --alias:@=.),
    cd: Path.expand("../assets", __DIR__),
    env: %{"NODE_PATH" => [Path.expand("../deps", __DIR__), Mix.Project.build_path()]}
  ]

config :tailwind,
  version: "4.1.12",
  tournament_ui: [
    args: ~w(
      --input=assets/css/app.css
      --output=priv/static/assets/css/app.css
    ),
    cd: Path.expand("..", __DIR__)
  ]

# The nix devshell exports MIX_TAILWIND_PATH / MIX_ESBUILD_PATH because the
# binaries these packages download are dynamically linked and cannot exec on
# NixOS; when the vars are unset (e.g. plain macOS), the download path is used.
if tailwind_path = System.get_env("MIX_TAILWIND_PATH") do
  config :tailwind, path: tailwind_path
end

if esbuild_path = System.get_env("MIX_ESBUILD_PATH") do
  config :esbuild, path: esbuild_path
end

config :logger, :default_formatter,
  format: "$time $metadata[$level] $message\n",
  metadata: [:request_id]

config :phoenix, :json_library, Jason

import_config "#{config_env()}.exs"
