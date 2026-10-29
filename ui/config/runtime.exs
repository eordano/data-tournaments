import Config

if System.get_env("PHX_SERVER") do
  config :tournament_ui, TournamentUiWeb.Endpoint, server: true
end

config :tournament_ui, TournamentUiWeb.Endpoint,
  http: [port: String.to_integer(System.get_env("PORT", "4000"))]

if config_env() == :prod do
  secret_key_base =
    System.get_env("SECRET_KEY_BASE") ||
      raise """
      environment variable SECRET_KEY_BASE is missing.
      You can generate one by calling: mix phx.gen.secret
      """

  host = System.get_env("PHX_HOST") || "example.com"

  issuer = System.get_env("OIDC_ISSUER") || raise "OIDC_ISSUER is missing"
  client_id = System.get_env("OIDC_CLIENT_ID") || raise "OIDC_CLIENT_ID is missing"

  secret_path =
    System.get_env("OIDC_CLIENT_SECRET_FILE") || raise "OIDC_CLIENT_SECRET_FILE is missing"

  client_secret = secret_path |> File.read!() |> String.trim()
  if client_secret == "", do: raise("OIDC client secret file is empty")

  legacy_actor_mappings =
    case System.get_env("OIDC_EORDANO_SUB") do
      nil -> %{}
      "" -> %{}
      subject -> %{{issuer, subject} => "eordano"}
    end

  config :tournament_ui, :oidc,
    issuer: issuer,
    client_id: client_id,
    client_secret: client_secret,
    session_ttl_seconds: 43_200,
    end_session_endpoint: issuer <> "/protocol/openid-connect/logout",
    provider_label: System.get_env("OIDC_PROVIDER_LABEL") || "single sign-on",
    legacy_actor_mappings: legacy_actor_mappings

  config :tournament_ui, :dns_cluster_query, System.get_env("DNS_CLUSTER_QUERY")

  config :tournament_ui, TournamentUiWeb.Endpoint,
    url: [host: host, port: 443, scheme: "https"],
    http: [
      ip: {0, 0, 0, 0, 0, 0, 0, 0}
    ],
    secret_key_base: secret_key_base
end
