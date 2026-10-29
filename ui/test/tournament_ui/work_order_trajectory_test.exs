defmodule TournamentUi.WorkOrderTrajectoryTest do
  use ExUnit.Case, async: true
  alias TournamentUi.WorkOrderTrajectory

  test "keeps recorded replay order and excludes other work orders" do
    lane = %{
      id: 19,
      work_orders: [
        %{
          id: 30,
          work_order: %{"goal" => "Fix callbacks", "acceptance_criteria" => ["Runs once"]}
        }
      ],
      gate_attempts: [
        %{
          id: 1,
          gate_name: "Recorded baseline: 3 failures",
          output: %{"log" => "red"},
          verdict: "FAIL"
        },
        %{
          id: 2,
          gate_name: "Recorded candidate: 7 pass",
          output: %{"log" => "green"},
          verdict: "PASS"
        }
      ],
      comments: [%{id: 4, body: "patch.diff\n+ fix"}],
      evaluations: []
    }

    activity = [
      %{id: 8, lane_id: 20, actor: "other", detail: %{"message" => "unrelated"}},
      %{
        id: 9,
        lane_id: 19,
        actor: "Codex",
        detail: %{"sequence" => 1, "command" => "node --test", "exit_code" => 0}
      }
    ]

    events = WorkOrderTrajectory.events(lane, activity)

    assert Enum.map(events, & &1.id) == [
             "work-order-30",
             "check-1",
             "activity-9",
             "patch-4",
             "check-2"
           ]

    assert Enum.at(events, 2).body == "node --test"
    assert Jason.decode!(Enum.at(events, 2).record)["detail"]["exit_code"] == 0
    assert List.last(events).body == "green"
  end
end
