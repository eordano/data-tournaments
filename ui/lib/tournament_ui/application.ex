defmodule TournamentUi.Application do
  @moduledoc false

  use Application

  @impl true
  def start(_type, _args) do
    children = [
      TournamentUiWeb.Telemetry,
      {DNSCluster, query: Application.get_env(:tournament_ui, :dns_cluster_query) || :ignore},
      {Phoenix.PubSub, name: TournamentUi.PubSub},
      # Stable owner of the background-job registry tables; must outlive
      # every LiveView that starts or observes a job.
      TournamentUi.OptimizerRunner.Tables,
      TournamentUiWeb.Endpoint
    ]

    children =
      if Application.get_env(:tournament_ui, :mock_oidc, false),
        do: [{TournamentUi.MockOidc, []} | children],
        else: children

    opts = [strategy: :one_for_one, name: TournamentUi.Supervisor]
    Supervisor.start_link(children, opts)
  end

  @impl true
  def config_change(changed, _new, removed) do
    TournamentUiWeb.Endpoint.config_change(changed, removed)
    :ok
  end
end
