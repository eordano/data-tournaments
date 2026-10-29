defmodule TournamentUi.ExecutionOutcome do
  @moduledoc "Evidence-backed explanation of legacy dispatch outcomes."
  alias TournamentUi.Paths

  def for_execution(%{state: "failed", detail: "WorkOrderRefused: " <> reason})
      when byte_size(reason) > 0 do
    %{
      kind: :refuted,
      title: "Findings need review",
      message: "The agent disputes the work-order premise: " <> reason,
      next:
        "Review the cited source and checks before accepting this finding or clarifying the work order. No new fix is claimed."
    }
  end

  def for_execution(%{state: "authored", fix_branch_id: nil} = execution) do
    %{
      kind: :investigation,
      title: "Investigation recorded · no fix yet",
      message:
        "The agent collected evidence without changing code. The original issue remains unresolved.",
      next:
        "Continue implementation in the owning repository using these findings, then run regression checks and code review. No priority vote is needed again.",
      report: investigation_report(Map.get(execution, :detail, ""))
    }
  end

  def for_execution(%{state: "failed", detail: detail}), do: turn_limit(detail) || stuck(detail)
  def for_execution(_), do: nil

  defp turn_limit(detail) do
    case Regex.run(
           ~r/\AAuthoringError: microVM (?:exited [0-9]+|agent did not finish): Iteration budget reached \(([1-9][0-9]*)\/\1\).*; log sha256:([0-9a-f]{64})\z/s,
           detail || ""
         ) do
      [_, turns, digest] ->
        %{
          kind: :turn_limit,
          title: "Stopped at #{turns} turns",
          turn_limit: String.to_integer(turns),
          log_digest: digest,
          message: "The agent reached its turn limit without completing a verified fix.",
          next:
            "Automatic retry is disabled for this attempt. Its evidence is retained; a smaller, grounded implementation scope is needed before another attempt."
        }

      _ ->
        nil
    end
  end

  defp investigation_report(detail) do
    with [_, digest] <- Regex.run(~r/Report sha256:([0-9a-f]{64})/, detail),
         path = Path.join([Paths.home(), "investigation-reports", digest <> ".json"]),
         {:ok, body} <- bounded_read(path, 32768),
         ^digest <- :crypto.hash(:sha256, body) |> Base.encode16(case: :lower),
         {:ok, %{"summary" => summary, "unresolved" => unresolved, "owner" => owner} = report} <-
           Jason.decode(body),
         true <- is_binary(summary) && is_list(unresolved) && is_binary(owner) do
      Map.take(report, ["summary", "unresolved", "owner", "checks", "evidence"])
    else
      _ -> nil
    end
  end

  defp stuck("AuthoringError: microVM agent stuck: " <> detail) do
    case Regex.run(
           ~r/\A([A-Za-z_][A-Za-z0-9_]{0,99}) repeated ([1-9][0-9]*) times with identical arguments and unchanged results; log sha256:([0-9a-f]{64})\z/,
           detail
         ) do
      [_, tool, count, digest] ->
        %{
          kind: :agent_stuck,
          title: "Agent stuck",
          log_digest: digest,
          message:
            "Stopped after #{tool} returned the same result #{count} times without progress. No verified fix was produced.",
          next:
            "Use the retained evidence to correct the agent's approach before continuing implementation. Priority is unchanged."
        }

      _ ->
        failed_tool("AuthoringError: microVM agent stuck: " <> detail)
    end
  end

  defp stuck(detail), do: failed_tool(detail)

  defp failed_tool(detail) do
    case Regex.run(
           ~r/(?:\A|\n)(?:AuthoringError: )?microVM agent stuck: ([A-Za-z_][A-Za-z0-9_]{0,99}) failed ([1-9][0-9]*) times with identical arguments; log sha256:([0-9a-f]{64})(?:\z|\n)/,
           detail || ""
         ) do
      [_, tool, count, digest] ->
        %{
          kind: :agent_stuck,
          title: "Agent stuck",
          log_digest: digest,
          message:
            "Stopped after #{tool} failed #{count} times with identical arguments. No verified fix was produced.",
          next:
            "Review the tool failure and clarify the task or repair the environment before another attempt."
        }

      _ ->
        nil
    end
  end

  def for_dispatch(nil, _item), do: nil

  def for_dispatch(dispatch, item) do
    digest = if dispatch.outcome in ["failed", "routed-to-human"], do: turn_limit_evidence(item)

    cond do
      dispatch.outcome not in ["failed", "routed-to-human"] ->
        nil

      stuck(dispatch.detail) ->
        stuck(dispatch.detail)

      digest ->
        %{
          kind: :turn_limit,
          log_digest: digest.digest,
          turn_limit: digest.turns,
          title: "Stopped at #{digest.turns} turns",
          message:
            "The agent used all #{digest.turns} turns without completing this work order. No verified fix was produced.",
          next:
            "Automatic retry is disabled for this attempt. Read the evidence, save findings, or create a clarified follow-up with a smaller, explicit scope."
        }

      String.contains?(dispatch.detail || "", "EMPTY diff") ->
        %{
          kind: :no_patch,
          title: "No patch produced",
          message:
            "The attempt ended without code changes. The empty-diff error does not explain why the agent stopped.",
          next:
            "Inspect the agent logs before deciding whether to clarify the task or report an execution problem."
        }

      true ->
        nil
    end
  end

  defp turn_limit_evidence(item) do
    key = :crypto.hash(:sha256, item) |> Base.encode16(case: :lower)
    path = Path.join([Paths.home(), "execution-outcomes", key])

    with {:ok, summary} <- bounded_read(path, 4096),
         {:ok,
          %{"item_id" => ^item, "digest" => digest, "stop_reason" => "turn_limit"} = evidence} <-
           Jason.decode(summary),
         true <- is_binary(digest) && Regex.match?(~r/\A[0-9a-f]{64}\z/, digest) do
      turns = Map.get(evidence, "turn_limit", 60)
      if is_integer(turns) and turns > 0, do: %{digest: digest, turns: turns}
    else
      _ -> nil
    end
  end

  defp bounded_read(path, limit) do
    with {:ok, %{type: :regular, size: size}} when size <= limit <- File.lstat(path),
         {:ok, body} when byte_size(body) <= limit <- File.read(path) do
      {:ok, body}
    else
      _ -> {:error, :unavailable}
    end
  end
end
