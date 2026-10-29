defmodule TournamentUi.CampaignHub do
  @moduledoc """
  Read-only assembly for /campaigns/:name (docs/design/operator-environment-v13.md §4). Linkage,
  most honest first: fix branches by finding FK; release runs by `fix_branch_ship` rows, else
  workflow ids carrying the campaign name tagged `source: :prefix`; domains/pipeline by the
  immutable `campaign_domain_link` row, else a labelled name-prefix fallback. Missing tables are
  empty sections (ADR 0001 §2: Python owns schema and writes).
  """

  alias TournamentUi.Db
  alias TournamentUi.Domains
  alias TournamentUi.Environment
  alias TournamentUi.FixBranches
  alias TournamentUi.WorkflowRuns

  @doc "`%{domains, branches, releases: [%{workflow_id, branch_id, run, source: :ship | :prefix}], bindings}` for a campaign map with `:id` and `:name`; domains come from campaign_domain_link, else every domain whose name starts with the campaign name."
  def load(%{id: campaign_id, name: campaign_name}) do
    finding_ids = campaign_id |> finding_ids() |> MapSet.new()

    domain_names = campaign_domains(campaign_id, campaign_name)

    dispatch_branch_ids = domain_names |> dispatched_branch_ids() |> MapSet.new()

    branches =
      Enum.filter(FixBranches.list_branches(), fn branch ->
        (branch.finding_id != nil and MapSet.member?(finding_ids, branch.finding_id)) or
          MapSet.member?(dispatch_branch_ids, branch.id)
      end)

    %{
      domains: domain_names,
      branches: branches,
      releases: releases(branches, campaign_name),
      bindings: Environment.bindings_for_domains(domain_names)
    }
  end

  defp campaign_domains(campaign_id, campaign_name) do
    sql = """
    SELECT d.name
    FROM campaign_domain_link l
    JOIN domain d ON d.id=l.domain_id
    WHERE l.campaign_id=?
    ORDER BY d.id
    """

    case query(sql, [campaign_id]) do
      {:ok, [[name] | _]} -> [name]
      _ -> prefix_domains(campaign_name)
    end
  end

  defp prefix_domains(campaign_name) do
    Domains.list()
    |> Enum.map(& &1.name)
    |> Enum.filter(&String.starts_with?(&1, campaign_name))
  end

  defp dispatched_branch_ids([]), do: []

  defp dispatched_branch_ids(domain_names) do
    sql = """
    SELECT DISTINCT w.fix_branch_id
    FROM work_dispatch w
    JOIN domain d ON d.id=w.domain_id
    WHERE d.name IN (#{Db.placeholders(domain_names)})
      AND w.outcome='authored'
      AND w.fix_branch_id IS NOT NULL
    """

    case query(sql, domain_names) do
      {:ok, rows} -> Enum.map(rows, fn [id] -> id end)
      _ -> []
    end
  end

  defp releases(branches, campaign_name) do
    case ship_releases(branches) do
      [] -> prefix_releases(campaign_name)
      ships -> ships
    end
  end

  defp ship_releases(branches) do
    branches
    |> Enum.map(& &1.id)
    |> ship_rows()
    |> Enum.uniq_by(& &1.workflow_id)
    |> Enum.map(fn ship ->
      %{
        workflow_id: ship.workflow_id,
        branch_id: ship.fix_branch_id,
        run: WorkflowRuns.get_run(ship.workflow_id),
        source: :ship
      }
    end)
  end

  defp prefix_releases(campaign_name) do
    WorkflowRuns.list_runs()
    |> Enum.filter(&String.contains?(&1.temporal_workflow_id, campaign_name))
    |> Enum.map(fn run ->
      %{workflow_id: run.temporal_workflow_id, branch_id: nil, run: run, source: :prefix}
    end)
  end

  defp finding_ids(campaign_id) do
    case query("SELECT id FROM finding WHERE campaign_id = ?", [campaign_id]) do
      {:ok, rows} -> Enum.map(rows, fn [id] -> id end)
      _ -> []
    end
  end

  defp ship_rows([]), do: []

  defp ship_rows(branch_ids) do
    sql = """
    SELECT id, fix_branch_id, workflow_id, tested_sha, requested_by, created_at
    FROM fix_branch_ship WHERE fix_branch_id IN (#{Db.placeholders(branch_ids)})
    ORDER BY id DESC
    """

    Db.rows(
      query(sql, branch_ids),
      ~w(id fix_branch_id workflow_id tested_sha requested_by created_at)a
    )
  end

  defp query(sql, params), do: Db.query(sql, params)
end
