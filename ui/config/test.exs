import Config

config :tournament_ui, TournamentUiWeb.Endpoint,
  http: [ip: {127, 0, 0, 1}, port: 4002],
  secret_key_base: "nIWYb0blJyHUnHdtz5tiUTAYE9A9mobGWwXIN8ffaK+H7zzFDfsZlnRBiapJ3n6i",
  server: false

test_issuer = "https://oidc.test/realms/master"

config :tournament_ui, :oidc,
  issuer: test_issuer,
  client_id: "data-tournaments-test",
  client_secret: "test-client-secret",
  session_ttl_seconds: 43_200,
  end_session_endpoint: test_issuer <> "/protocol/openid-connect/logout",
  legacy_actor_mappings: %{
    {test_issuer, "test:test-user"} => "test-user",
    {test_issuer, "test:alice"} => "alice",
    {test_issuer, "test:ed"} => "ed",
    {test_issuer, "test:view-only"} => "view-only"
  }

config :logger, level: :warning

config :phoenix, :plug_init_mode, :runtime

config :phoenix_live_view,
  enable_expensive_runtime_checks: true

config :phoenix,
  sort_verified_routes_query_params: true
