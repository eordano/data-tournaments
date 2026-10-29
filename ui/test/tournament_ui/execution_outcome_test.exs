defmodule TournamentUi.ExecutionOutcomeTest do
  use ExUnit.Case, async: false
  import TournamentUi.TestSeed
  alias TournamentUi.ExecutionOutcome

  setup do
    previous = System.get_env("DATA_TOURNAMENTS_HOME")
    home = tmp_home!("outcome")

    on_exit(fn ->
      restore_env("DATA_TOURNAMENTS_HOME", previous)
      File.rm_rf!(home)
    end)

    %{home: home}
  end

  test "empty diff alone is not proof of a turn limit" do
    result = ExecutionOutcome.for_dispatch(%{outcome: "failed", detail: "EMPTY diff"}, "item")
    assert result.kind == :no_patch
  end

  test "a validated refutation is a reviewable finding, not a tool-loop failure" do
    detail = "WorkOrderRefused: The requested guard already exists in SceneFacade.cs."
    result = ExecutionOutcome.for_execution(%{state: "failed", detail: detail})
    assert result.kind == :refuted
    assert result.title == "Findings need review"
    assert result.message =~ "SceneFacade.cs"
    assert result.next =~ "No new fix is claimed"
    assert TournamentUi.ProjectFlow.work_group(%{status: result.title}) == :review
    assert ExecutionOutcome.for_execution(%{state: "authored", detail: detail}) == nil

    assert ExecutionOutcome.for_execution(%{
             state: "failed",
             detail: "AuthoringError: " <> detail
           }) == nil

    assert ExecutionOutcome.for_execution(%{state: "failed", detail: "WorkOrderRefused: "}) == nil
  end

  test "only identity-bound worker summaries establish the stop reason", %{home: home} do
    root = Path.join(home, "execution-outcomes")
    digest = String.duplicate("a", 64)
    key = :crypto.hash(:sha256, "item") |> Base.encode16(case: :lower)
    File.mkdir_p!(root)
    path = Path.join(root, key)
    dispatch = %{outcome: "routed-to-human", detail: "EMPTY diff"}

    File.write!(
      path,
      Jason.encode!(%{item_id: "other", digest: digest, stop_reason: "turn_limit"})
    )

    assert ExecutionOutcome.for_dispatch(dispatch, "item").kind == :no_patch

    File.write!(
      path,
      Jason.encode!(%{item_id: "item", digest: digest, stop_reason: "turn_limit"})
    )

    assert ExecutionOutcome.for_dispatch(dispatch, "item").log_digest == digest
    assert ExecutionOutcome.for_dispatch(%{dispatch | outcome: "claimed"}, "item") == nil

    File.write!(
      path,
      Jason.encode!(%{item_id: "item", digest: "invalid", stop_reason: "turn_limit"})
    )

    assert ExecutionOutcome.for_dispatch(dispatch, "item").kind == :no_patch
  end

  test "hard loop stops are explicit failures, never a successful investigation" do
    detail =
      "AuthoringError: microVM agent stuck: read_file failed 5 times with identical arguments; log sha256:" <>
        String.duplicate("a", 64)

    result = ExecutionOutcome.for_execution(%{state: "failed", detail: detail})
    assert result.kind == :agent_stuck
    assert result.title == "Agent stuck"
    assert result.message =~ "5 times"
    assert ExecutionOutcome.for_execution(%{state: "authored", detail: detail}) == nil

    assert ExecutionOutcome.for_execution(%{state: "failed", detail: "Quoted text: " <> detail}) ==
             nil

    assert ExecutionOutcome.for_dispatch(%{outcome: "failed", detail: detail}, "item").kind ==
             :agent_stuck

    assert TournamentUi.ProjectFlow.work_group(%{status: "Agent stuck"}) == :review
  end

  test "corrected execution keeps its actual turn limit visible" do
    digest = String.duplicate("a", 64)

    outcome =
      ExecutionOutcome.for_execution(%{
        state: "failed",
        detail:
          "AuthoringError: microVM exited 1: Iteration budget reached (180/180) — response may be incomplete; log sha256:" <>
            digest
      })

    assert outcome.kind == :turn_limit
    assert outcome.turn_limit == 180
    assert outcome.log_digest == digest
    assert TournamentUi.ProjectFlow.work_group(%{status: outcome.title}) == :review
  end
end
