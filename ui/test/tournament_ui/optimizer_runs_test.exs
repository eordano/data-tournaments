defmodule TournamentUi.OptimizerRunsTest do
  use ExUnit.Case, async: false
  import TournamentUi.TestSeed

  alias TournamentUi.OptimizerRuns

  setup do
    home = tmp_home!("dt-opt-runs")

    python!(
      home,
      """
      from bin import judgement, optimizer_runs
      judgement.init_db()
      optimizer_runs.init()
      rid = optimizer_runs.start(domain='commit-msg', target='judge', rubric='pair-wheel-v2', prompt_name='judge-instructions:commit-msg')
      optimizer_runs.append_log(rid, 'starting')
      optimizer_runs.append_log(rid, 'metric: 0.8')
      optimizer_runs.finish(rid, status='done', exit_code=0, result={'candidate_version': 3, 'metric': 0.8})
      rid2 = optimizer_runs.start(domain='commit-msg', target='generator')
      """,
      langfuse_stub: true
    )

    on_exit(fn -> File.rm_rf!(home) end)
    :ok
  end

  test "list_for_domain returns newest-first" do
    rows = OptimizerRuns.list_for_domain("commit-msg")
    assert length(rows) == 2
    assert hd(rows).target == "generator"
    assert hd(rows).status == "running"
  end

  test "latest filters by target" do
    row = OptimizerRuns.latest(domain: "commit-msg", target: "judge")
    assert row.status == "done"
    assert row.result["candidate_version"] == 3
  end

  test "latest returns nil when no runs match" do
    assert OptimizerRuns.latest(domain: "nope", target: "judge") == nil
  end

  test "log accumulates lines" do
    row = OptimizerRuns.latest(domain: "commit-msg", target: "judge")
    assert row.log =~ "starting"
    assert row.log =~ "metric: 0.8"
  end
end
