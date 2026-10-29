defmodule TournamentUi.CampaignAutomation do
  @moduledoc "Read-only projection of the Python-owned automation ledger; the supervisor's worker advances runs, missing tables render as no run."

  @doc "Latest automation run for a campaign name, including its events."
  def latest(campaign_name) when is_binary(campaign_name) do
    sql = """
    SELECT r.id, r.campaign_id, r.domain_id, r.status, r.max_improvements,
           r.requested_by, r.identity_source, r.trace_id, r.last_error,
           r.created_at, r.updated_at, d.name
    FROM campaign_automation_run r
    JOIN campaign c ON c.id=r.campaign_id
    JOIN domain d ON d.id=r.domain_id
    WHERE c.name=? ORDER BY r.id DESC LIMIT 1
    """

    case query(sql, [campaign_name]) do
      {:ok, [row]} -> row |> decode_run() |> with_events()
      _ -> nil
    end
  end

  def latest(_), do: nil

  defp with_events(run) do
    sql = """
    SELECT id, status, actor, identity_source, source, detail_json, trace_id,
           created_at FROM campaign_automation_event WHERE run_id=? ORDER BY id
    """

    events =
      case query(sql, [run.id]) do
        {:ok, rows} -> Enum.map(rows, &decode_event/1)
        _ -> []
      end

    archived_refusals =
      Enum.filter(events, fn event ->
        event.detail["event"] == "legacy_refutation_archived"
      end)

    latest_dispatches = latest_dispatches(run)
    repair_attempts = repair_attempts(run)

    run
    |> Map.put(:events, events)
    |> Map.put(:archived_refusals, archived_refusals)
    |> Map.put(:dispatch_summary, summarize_dispatches(latest_dispatches))
    |> Map.put(:recent_dispatches, dispatch_history(run))
    |> Map.put(:active_dispatch, active_dispatch(run))
    |> Map.put(:repair_attempts, repair_attempts)
    |> Map.put(:active_repair, active_repair(repair_attempts))
    |> Map.put(:latest_repair, List.last(repair_attempts))
    |> Map.put(:retry_request, retry_request(run))
  end

  defp retry_request(run) do
    sql = """
    SELECT request.id, request.blocked_event_id,
           request.validation_revision_no,
           request.validation_environment_digest,
           request.requested_by, request.identity_source, request.source,
           request.requested_at, COALESCE(event.state, 'queued'),
           event.worker_actor, event.worker_source, event.detail_json,
           event.created_at
    FROM campaign_automation_retry_request request
    LEFT JOIN campaign_automation_retry_event event ON event.id=(
      SELECT MAX(latest.id) FROM campaign_automation_retry_event latest
      WHERE latest.request_id=request.id)
    WHERE request.run_id=? ORDER BY request.id DESC LIMIT 1
    """

    case query(sql, [run.id]) do
      {:ok,
       [
         [
           id,
           blocked_event_id,
           revision_no,
           digest,
           requested_by,
           identity_source,
           source,
           requested_at,
           state,
           worker_actor,
           worker_source,
           detail_json,
           updated_at
         ]
       ]} ->
        %{
          id: id,
          blocked_event_id: blocked_event_id,
          validation_revision_no: revision_no,
          validation_environment_digest: digest,
          requested_by: requested_by,
          identity_source: identity_source,
          source: source,
          requested_at: requested_at,
          state: state,
          worker_actor: worker_actor,
          worker_source: worker_source,
          detail: decode_json(detail_json),
          updated_at: updated_at || requested_at
        }

      _ ->
        nil
    end
  end

  defp latest_dispatches(run) do
    sql = """
    SELECT w.id, selected.standing_rank, selected.item_id,
           COALESCE(w.work_type, snapshot.work_type, ''),
           CASE WHEN resolution.id IS NOT NULL THEN 'discarded-by-judge'
                ELSE COALESCE(w.outcome, 'queued') END,
           COALESCE(w.branch_name, ''), w.refusal_id,
           COALESCE(w.detail, resolution.detail, ''),
           COALESCE(w.created_at, resolution.resolved_at), 0, resolution.id
    FROM campaign_automation_selection selected
    LEFT JOIN campaign_automation_selection_snapshot snapshot
      ON snapshot.run_id=selected.run_id AND snapshot.item_id=selected.item_id
    LEFT JOIN campaign_automation_selection_resolution resolution
      ON resolution.run_id=selected.run_id AND resolution.item_id=selected.item_id
    LEFT JOIN campaign_automation_dispatch binding ON binding.id = (
      SELECT MAX(latest.id)
      FROM campaign_automation_dispatch latest
      JOIN work_dispatch latest_work ON latest_work.id=latest.dispatch_id
      WHERE latest.run_id=selected.run_id AND latest.item_id=selected.item_id
        AND latest_work.dispatch_key=snapshot.dispatch_key
    )
    LEFT JOIN work_dispatch w
      ON w.id=binding.dispatch_id AND w.dispatch_key=snapshot.dispatch_key
    WHERE selected.run_id=?
    ORDER BY selected.standing_rank
    """

    case query(sql, [run.id]) do
      {:ok, rows} -> Enum.map(rows, &decode_dispatch_history/1)
      _ -> []
    end
  end

  defp dispatch_history(run) do
    sql = """
    SELECT w.id, selected.standing_rank, selected.item_id,
           COALESCE(w.work_type, snapshot.work_type, ''),
           CASE WHEN resolution.id IS NOT NULL THEN 'discarded-by-judge'
                ELSE COALESCE(w.outcome, 'queued') END,
           COALESCE(w.branch_name, ''), w.refusal_id,
           COALESCE(w.detail, resolution.detail, ''),
           COALESCE(w.created_at, resolution.resolved_at),
           CASE WHEN binding.id IS NULL OR w.outcome='routed-to-human' THEN NULL ELSE (
             SELECT COUNT(*)
             FROM campaign_automation_dispatch prior
             JOIN work_dispatch prior_work ON prior_work.id=prior.dispatch_id
             WHERE prior.run_id=binding.run_id AND prior.item_id=binding.item_id
               AND prior_work.dispatch_key=snapshot.dispatch_key
               AND prior_work.outcome IN ('claimed','failed','authored')
               AND prior.id<=binding.id
           ) END,
           resolution.id
    FROM campaign_automation_selection selected
    LEFT JOIN campaign_automation_selection_snapshot snapshot
      ON snapshot.run_id=selected.run_id AND snapshot.item_id=selected.item_id
    LEFT JOIN campaign_automation_selection_resolution resolution
      ON resolution.run_id=selected.run_id AND resolution.item_id=selected.item_id
    LEFT JOIN campaign_automation_dispatch binding
      ON binding.run_id=selected.run_id AND binding.item_id=selected.item_id
     AND EXISTS (
       SELECT 1 FROM work_dispatch bound_work
       WHERE bound_work.id=binding.dispatch_id
         AND bound_work.dispatch_key=snapshot.dispatch_key
     )
    LEFT JOIN work_dispatch w
      ON w.id=binding.dispatch_id AND w.dispatch_key=snapshot.dispatch_key
    WHERE selected.run_id=?
    ORDER BY selected.standing_rank, binding.id
    """

    case query(sql, [run.id]) do
      {:ok, rows} -> Enum.map(rows, &decode_dispatch_history/1)
      _ -> []
    end
  end

  defp decode_dispatch_history([
         id,
         rank,
         item_id,
         work_type,
         outcome,
         branch_name,
         refusal_id,
         detail,
         created_at,
         attempt_no,
         resolution_id
       ]) do
    %{
      id: id,
      dom_id:
        cond do
          id -> "dispatch-#{id}"
          resolution_id -> "selection-resolution-#{resolution_id}"
          true -> "queued-rank-#{rank}"
        end,
      rank: rank,
      item_id: item_id,
      work_type: work_type,
      outcome: outcome,
      branch_name: branch_name,
      refusal_id: refusal_id,
      detail: detail,
      created_at: created_at,
      attempt_no: attempt_no
    }
  end

  defp summarize_dispatches(dispatches) do
    authored = Enum.count(dispatches, &(&1.outcome == "authored"))
    human = Enum.count(dispatches, &(&1.outcome == "routed-to-human"))
    discarded = Enum.count(dispatches, &(&1.outcome == "discarded-by-judge"))
    failed = Enum.count(dispatches, &(&1.outcome == "failed"))
    claimed = Enum.count(dispatches, &(&1.outcome == "claimed"))
    queued = Enum.count(dispatches, &(&1.outcome == "queued"))

    %{
      total: length(dispatches),
      authored: authored,
      human: human,
      failed: failed,
      claimed: claimed,
      queued: queued,
      discarded: discarded,
      resolved: authored + human + discarded + failed
    }
  end

  defp active_dispatch(run) do
    sql = """
    SELECT w.id, selected.standing_rank, w.item_id, w.branch_name, w.created_at,
           (SELECT COUNT(*)
            FROM campaign_automation_selection open_selected
            JOIN campaign_automation_selection_snapshot open_snapshot
              ON open_snapshot.run_id=open_selected.run_id
             AND open_snapshot.item_id=open_selected.item_id
            JOIN campaign_automation_dispatch open_binding ON open_binding.id=(
              SELECT MAX(latest.id)
              FROM campaign_automation_dispatch latest
              JOIN work_dispatch latest_work ON latest_work.id=latest.dispatch_id
              WHERE latest.run_id=open_selected.run_id
                AND latest.item_id=open_selected.item_id
                AND latest_work.dispatch_key=open_snapshot.dispatch_key)
            JOIN work_dispatch open
              ON open.id=open_binding.dispatch_id
             AND open.dispatch_key=open_snapshot.dispatch_key
            WHERE open_selected.run_id=? AND open.outcome='claimed') AS open_count,
           (SELECT COUNT(*) FROM work_dispatch_recovery recovery
            WHERE recovery.dispatch_id=w.id) AS recovery_count,
           (SELECT MAX(created_at) FROM work_dispatch_recovery recovery
            WHERE recovery.dispatch_id=w.id) AS recovered_at
    FROM campaign_automation_selection selected
    JOIN campaign_automation_selection_snapshot snapshot
      ON snapshot.run_id=selected.run_id AND snapshot.item_id=selected.item_id
    JOIN campaign_automation_dispatch binding ON binding.id=(
      SELECT MAX(latest.id)
      FROM campaign_automation_dispatch latest
      JOIN work_dispatch latest_work ON latest_work.id=latest.dispatch_id
      WHERE latest.run_id=selected.run_id AND latest.item_id=selected.item_id
        AND latest_work.dispatch_key=snapshot.dispatch_key)
    JOIN work_dispatch w
      ON w.id=binding.dispatch_id AND w.dispatch_key=snapshot.dispatch_key
    WHERE selected.run_id=? AND w.outcome='claimed'
    ORDER BY selected.standing_rank, binding.id DESC LIMIT 1
    """

    case query(sql, [run.id, run.id]) do
      {:ok, [row]} -> decode_dispatch(row)
      _ -> nil
    end
  end

  defp decode_dispatch([
         id,
         rank,
         item_id,
         branch_name,
         claimed_at,
         open_count,
         recovery_count,
         recovered_at
       ]) do
    %{
      id: id,
      rank: rank,
      item_id: item_id,
      branch_name: branch_name,
      claimed_at: claimed_at,
      open_count: open_count,
      recovery_count: recovery_count,
      recovered_at: recovered_at
    }
  end

  defp repair_attempts(run) do
    sql = """
    SELECT repair.id, repair.fix_branch_id, repair.source_validation_id,
           repair.attempt_no, repair.max_attempts, repair.state,
           repair.result_validation_id, repair.source_sha, repair.result_sha,
           repair.source_log_digest, repair.detail_json,
           repair.worker_lease_id, repair.lease_expires_at,
           repair.actor, repair.identity_source, repair.source, repair.trace_id,
           repair.created_at, branch.branch_name,
           source_validation.id, source_validation.tested_sha,
           source_validation.passed, source_validation.log_digest,
           result_validation.id, result_validation.tested_sha,
           result_validation.passed, result_validation.log_digest,
           CASE
             WHEN repair.worker_lease_id IS NOT NULL
              AND length(trim(repair.worker_lease_id)) > 0
              AND repair.lease_expires_at IS NOT NULL
              AND julianday(repair.lease_expires_at) > julianday('now')
             THEN 1 ELSE 0
           END
    FROM campaign_automation_repair_event repair
    JOIN fix_branch branch ON branch.id=repair.fix_branch_id
    JOIN fix_branch_validation source_validation
      ON source_validation.id=repair.source_validation_id
     AND source_validation.fix_branch_id=repair.fix_branch_id
     AND source_validation.tested_sha=repair.source_sha
     AND source_validation.log_digest=repair.source_log_digest
    LEFT JOIN fix_branch_validation result_validation
      ON result_validation.id=repair.result_validation_id
     AND result_validation.fix_branch_id=repair.fix_branch_id
     AND result_validation.tested_sha=repair.result_sha
    WHERE repair.run_id=?
    ORDER BY repair.attempt_no, repair.id
    """

    case query(sql, [run.id]) do
      {:ok, rows} ->
        rows
        |> Enum.map(&decode_repair_event/1)
        |> Enum.group_by(&{&1.fix_branch_id, &1.attempt_no})
        |> Enum.map(fn {_attempt, events} -> List.last(events) end)
        |> Enum.sort_by(& &1.id)

      _ ->
        []
    end
  end

  defp decode_repair_event([
         id,
         fix_branch_id,
         source_validation_id,
         attempt_no,
         max_attempts,
         state,
         result_validation_id,
         source_sha,
         result_sha,
         source_log_digest,
         detail_json,
         worker_lease_id,
         lease_expires_at,
         actor,
         identity_source,
         source,
         trace_id,
         created_at,
         branch_name,
         joined_source_validation_id,
         source_tested_sha,
         source_passed,
         source_log_digest,
         joined_result_validation_id,
         result_tested_sha,
         result_passed,
         result_log_digest,
         lease_current
       ]) do
    detail = decode_json(detail_json)

    display_state =
      if state in ~w(running started heartbeat) do
        if lease_current == 1 and detail["classification"] != "infrastructure-error",
          do: "worker-reported-active",
          else: "interrupted"
      else
        state
      end

    %{
      id: id,
      fix_branch_id: fix_branch_id,
      branch_name: branch_name,
      attempt_no: attempt_no,
      max_attempts: max_attempts,
      state: state,
      display_state: display_state,
      source_sha: source_sha,
      result_sha: result_sha,
      source_log_digest: source_log_digest,
      detail: detail,
      worker_lease_id: worker_lease_id,
      lease_expires_at: lease_expires_at,
      actor: actor,
      identity_source: identity_source,
      source: source,
      trace_id: trace_id,
      created_at: created_at,
      source_validation: %{
        id: joined_source_validation_id,
        tested_sha: source_tested_sha,
        passed: source_passed == 1,
        log_digest: source_log_digest
      },
      result_validation:
        if(joined_result_validation_id,
          do: %{
            id: joined_result_validation_id,
            tested_sha: result_tested_sha,
            passed: result_passed == 1,
            log_digest: result_log_digest
          },
          else: nil
        ),
      result_validation_id: result_validation_id,
      result_validation_ref_valid:
        is_nil(result_validation_id) or result_validation_id == joined_result_validation_id,
      source_validation_ref_valid: source_validation_id == joined_source_validation_id
    }
  end

  defp active_repair(attempts) do
    case List.last(attempts) do
      %{display_state: state} = attempt
      when state in ~w(queued worker-reported-active interrupted authored failed) ->
        attempt

      _ ->
        nil
    end
  end

  defp decode_run([
         id,
         campaign_id,
         domain_id,
         status,
         max_improvements,
         requested_by,
         identity_source,
         trace_id,
         last_error,
         created_at,
         updated_at,
         domain_name
       ]) do
    %{
      id: id,
      campaign_id: campaign_id,
      domain_id: domain_id,
      domain_name: domain_name,
      status: status,
      max_improvements: max_improvements,
      requested_by: requested_by,
      identity_source: identity_source,
      trace_id: trace_id,
      last_error: last_error,
      created_at: created_at,
      updated_at: updated_at
    }
  end

  defp decode_event([
         id,
         status,
         actor,
         identity_source,
         source,
         detail_json,
         trace_id,
         created_at
       ]) do
    %{
      id: id,
      status: status,
      actor: actor,
      identity_source: identity_source,
      source: source,
      detail: decode_json(detail_json),
      trace_id: trace_id,
      created_at: created_at
    }
  end

  defp decode_json(value) do
    case Jason.decode(value || "{}") do
      {:ok, map} when is_map(map) -> map
      _ -> %{}
    end
  end

  defp query(sql, params), do: TournamentUi.Db.query(sql, params)
end
