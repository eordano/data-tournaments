defmodule TournamentUi.WorkOrderTrajectory do
  @moduledoc "Read-only work-order events with their original records."

  def events(nil, _activity), do: []

  def events(lane, activity) do
    orders = Enum.map(lane.work_orders, &event("work-order", &1, "Work order", contract(&1)))

    actions =
      activity
      |> Enum.filter(&(&1.lane_id == lane.id))
      |> Enum.sort_by(&{Map.get(&1.detail, "sequence", &1.id), &1.id})
      |> Enum.map(fn action ->
        detail = action.detail
        body = detail["message"] || detail["command"] || Jason.encode!(detail, pretty: true)
        event("activity", action, action.actor, body)
      end)

    gates =
      Enum.map(
        lane.gate_attempts,
        &event("check", &1, &1.gate_name, output(&1.output), &1.verdict)
      )

    {baseline, checks} =
      Enum.split_with(gates, &String.starts_with?(&1.title, "Recorded baseline:"))

    patches =
      lane.comments
      |> Enum.filter(&String.starts_with?(&1.body, "patch.diff\n"))
      |> Enum.map(&event("patch", &1, "Patch", &1.body))

    reviews =
      Enum.map(
        lane.evaluations,
        &event("review", &1, &1.reviewer, Jason.encode!(&1, pretty: true), &1.verdict)
      )

    orders ++ baseline ++ actions ++ patches ++ checks ++ reviews
  end

  defp contract(order) do
    data = order.work_order
    Enum.join([data["goal"] || data["title"] || ""] ++ (data["acceptance_criteria"] || []), "\n")
  end

  defp output(%{"log" => log}), do: log
  defp output(value), do: Jason.encode!(value, pretty: true)

  defp event(kind, record, title, body, result \\ nil) do
    %{
      id: "#{kind}-#{record.id}",
      title: title,
      body: body,
      result: result,
      record: Jason.encode!(record, pretty: true)
    }
  end
end
