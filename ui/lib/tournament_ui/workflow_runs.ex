defmodule TournamentUi.WorkflowRuns do
  @moduledoc "Read-only adapter over `workflow_run` (ADR 0001 §4 step 6; written only by Python Temporal Activities; missing table reads as empty)."

  alias TournamentUi.Db

  @keys ~w(id spec_digest temporal_workflow_id temporal_run_id status environment_id detail
           stage_history started_at finished_at)a
  @columns Enum.join(@keys, ", ")

  @doc "Workflow runs newest first, `status:` filter, `limit:` (default 50); each row carries `stage_count` from the parsed `stage_history`."
  def list_runs(opts \\ []) do
    status = Keyword.get(opts, :status)
    limit = Keyword.get(opts, :limit, 50)

    {where, params} =
      case status do
        nil -> {"", []}
        s -> {" WHERE status = ?", [s]}
      end

    sql =
      "SELECT #{@columns} FROM workflow_run#{where} ORDER BY id DESC LIMIT ?"

    case query(sql, params ++ [limit]) do
      {:ok, rows} -> Enum.map(rows, &row_to_map/1)
      _ -> []
    end
  end

  @doc """
  Newest run for a temporal workflow id (retries/continue-as-new mint new
  run ids), with parsed `detail` and `stage_history`. Nil when unknown or
  when the table is missing.
  """
  def get_run(workflow_id) when is_binary(workflow_id) do
    sql =
      "SELECT #{@columns} FROM workflow_run WHERE temporal_workflow_id = ? " <>
        "ORDER BY id DESC LIMIT 1"

    case query(sql, [workflow_id]) do
      {:ok, [row | _]} -> row_to_map(row)
      _ -> nil
    end
  end

  def get_run(_), do: nil

  defp row_to_map(row) do
    run = Db.row(row, @keys, detail: :map, stage_history: :list)
    Map.put(run, :stage_count, length(run.stage_history))
  end

  defp query(sql, params), do: Db.query(sql, params)
end
