defmodule TournamentUi.ProjectFlow do
  @moduledoc "Project workflow: existing backend records, one authenticated write boundary."
  alias TournamentUi.Accounts.Scope
  alias TournamentUi.{Db, Catalog, CampaignAutomation, CampaignLoop, WorkOrderTrajectory}

  def source_catalog do
    path =
      System.get_env("DATA_TOURNAMENTS_SOURCE_CATALOG") ||
        "/var/lib/data-tournaments-sources/catalog.json"

    with {:ok, %{size: size}} when size <= 30_000_000 <- File.stat(path),
         {:ok, body} <- File.read(path),
         {:ok, %{"schema" => 1, "entries" => entries} = catalog} when is_list(entries) <-
           Jason.decode(body) do
      catalog
    else
      _ ->
        %{
          "entries" => [],
          "errors" => ["Lore/Umbrella source catalog is unavailable"],
          "collected_at" => nil
        }
    end
  end

  def unity_workers do
    path =
      System.get_env("UNITY_POOL_STATUS") || "/var/lib/data-tournaments-unity-pool/status.json"

    with {:ok, %{size: size}} when size < 1_000_000 <- File.stat(path),
         {:ok, body} <- File.read(path),
         {:ok, %{"schema" => 1, "workers" => workers, "collected_at" => collected}} <-
           Jason.decode(body),
         {:ok, timestamp, _} <- DateTime.from_iso8601(collected) do
      stale = DateTime.diff(DateTime.utc_now(), timestamp) > 300

      Enum.map(workers, fn worker ->
        %{
          id: worker["id"],
          platform: worker["platform"],
          version: worker["version"],
          status: if(stale, do: "stale", else: worker["status"]),
          blockers: worker["blockers"] || [],
          collected_at: collected
        }
      end)
    else
      _ -> []
    end
  end

  def unity_jobs(order, campaign \\ nil) do
    ref = order && order.id

    select =
      "SELECT j.id,j.fix_branch_id,f.branch_name,f.workorder_ref,j.head_sha,j.platform,j.worker_id,j.state,j.created_at,j.started_at,j.finished_at,j.error,j.log_tail,j.log_digest,(SELECT COUNT(*) FROM unity_validation_job ahead WHERE ahead.platform=j.platform AND ahead.id<j.id AND ahead.state IN ('queued','running')) FROM unity_validation_job j JOIN fix_branch f ON f.id=j.fix_branch_id "

    keys =
      ~w(id fix_branch_id branch_name workorder_ref head_sha platform worker_id state created_at started_at finished_at error log_tail log_digest ahead)a

    original =
      rows(
        select <>
          "WHERE (? IS NULL OR f.workorder_ref=?) AND (? IS NULL OR EXISTS (SELECT 1 FROM work_dispatch d JOIN campaign_domain_link l ON l.domain_id=d.domain_id WHERE d.fix_branch_id=f.id AND l.campaign_id=?)) ORDER BY j.id DESC LIMIT 30",
        [ref, ref, campaign && campaign.id, campaign && campaign.id],
        keys
      )

    corrected =
      rows(
        select <>
          "JOIN campaign_lane_execution e ON e.fix_branch_id=f.id JOIN campaign_loop_lane lane ON lane.id=e.lane_id WHERE (? IS NULL OR e.origin_item_id=? OR 'lane-'||lane.id=?) AND (? IS NULL OR lane.campaign_id=?) ORDER BY j.id DESC LIMIT 30",
        [ref, ref, ref, campaign && campaign.id, campaign && campaign.id],
        keys
      )

    (original ++ corrected)
    |> Enum.uniq_by(& &1.id)
    |> Enum.sort_by(& &1.id, :desc)
    |> Enum.take(30)
  end

  def projects, do: Catalog.list_projects()
  def project(name), do: Catalog.get_project(name)

  def sources(id) do
    rows(
      "SELECT id,name,kind,locator,config FROM source WHERE project_id=? AND status='active' ORDER BY id",
      [id],
      ~w(id name kind locator config)a,
      config: :map
    )
  end

  def campaigns(id) do
    rows(
      "SELECT c.id,c.name,c.objective,c.status,(SELECT r.status FROM campaign_automation_run r WHERE r.campaign_id=c.id ORDER BY r.id DESC LIMIT 1) FROM campaign c WHERE c.project_id=? ORDER BY c.id DESC",
      [id],
      ~w(id name objective status run_status)a
    )
  end

  def campaign(name) do
    rows(
      "SELECT c.id,c.name,c.objective,c.status,p.name FROM campaign c JOIN project p ON p.id=c.project_id WHERE c.name=?",
      [name],
      ~w(id name objective status project)a
    )
    |> List.first()
  end

  def domain(id) do
    rows(
      "SELECT d.id,d.name FROM campaign_domain_link l JOIN domain d ON d.id=l.domain_id WHERE l.campaign_id=?",
      [id],
      ~w(id name)a
    )
    |> List.first()
  end

  def priority_progress(nil), do: %{pending: 0, done: 0}

  def priority_progress(domain) do
    rows(
      "SELECT p.status,count(*) FROM pending_judgement p JOIN job_configuration c ON c.id=p.config_id WHERE p.domain_id=? AND c.rater_type='human' GROUP BY p.status",
      [domain.id],
      ~w(status count)a
    )
    |> Enum.reduce(%{pending: 0, done: 0}, fn row, acc ->
      case row.status do
        "pending" -> Map.put(acc, :pending, row.count)
        "done" -> Map.put(acc, :done, row.count)
        _ -> acc
      end
    end)
  end

  def orders(campaign) do
    domain = domain(campaign.id)

    generated =
      if domain do
        rows(
          "SELECT item_id,payload FROM generated_work_order WHERE domain_id=? ORDER BY created_at,item_id",
          [domain.id],
          ~w(id payload)a,
          payload: :map
        )
      else
        []
      end

    paired =
      if domain do
        rows(
          "SELECT trace_payload FROM pending_judgement WHERE domain_id=? ORDER BY id",
          [domain.id],
          [:payload],
          payload: :map
        )
        |> Enum.flat_map(fn %{payload: p} ->
          for side <- ~w(a b),
              is_map(p["card_#{side}"]),
              is_binary(p["item_#{side}"]),
              do: %{id: p["item_#{side}"], payload: p["card_#{side}"]}
        end)
      else
        []
      end

    loop = CampaignLoop.load(campaign.id)
    workers = campaign_agents(campaign)
    worker = List.first(workers)

    historical =
      Enum.map(loop.lanes, fn lane ->
        execution =
          rows(
            "SELECT id,state,origin_item_id,fix_branch_id,detail FROM campaign_lane_execution WHERE lane_id=? ORDER BY id DESC LIMIT 1",
            [lane.id],
            ~w(id state origin_item_id fix_branch_id detail)a
          )
          |> List.first()

        lane_worker =
          if execution && execution.state == "authoring" do
            origin_run =
              rows("SELECT run_id FROM campaign_lane_execution WHERE id=?", [execution.id], [:id])
              |> List.first()

            if origin_run, do: Enum.find(workers, &(&1.run_id == origin_run.id))
          end

        branch =
          if execution && execution.fix_branch_id do
            rows(
              "SELECT id,status FROM fix_branch WHERE id=?",
              [execution.fix_branch_id],
              ~w(id status)a
            )
            |> List.first()
          end

        %{
          execution: execution,
          outcome: TournamentUi.ExecutionOutcome.for_execution(execution),
          branch: branch,
          dispatch: nil,
          worker: lane_worker,
          activity: nil,
          review: nil,
          rank: nil,
          pr: if(branch, do: pull_request(branch.id)),
          id: "lane-#{lane.id}",
          payload: %{
            "title" => lane.title,
            "body" => lane.work_order && lane.work_order.lane_contract,
            "work_order" => lane.work_order && lane.work_order.work_order,
            "source_ref" => lane.work_order && lane.work_order.work_order["source_ref"]
          },
          status:
            cond do
              execution && execution.state == "authoring" && lane_worker ->
                "Agent running"

              execution && execution.state == "authoring" ->
                "Waiting for agent heartbeat"

              TournamentUi.ExecutionOutcome.for_execution(execution) ->
                TournamentUi.ExecutionOutcome.for_execution(execution).title

              execution && execution.state == "failed" ->
                "Agent failed"

              execution && execution.state == "excluded" ->
                "Closed upstream"

              execution && execution.state == "authored" && is_nil(branch) ->
                "Investigation recorded · no fix yet"

              branch && branch.status == "registered" ->
                "authored"

              branch ->
                branch.status

              campaign.status == "closed" ->
                "Historical replay"

              true ->
                lane.status
            end,
          lane: lane
        }
      end)

    ranks =
      if domain do
        TournamentUi.Standings.table(domain: domain.name).tables |> Enum.flat_map(& &1.standings)
      else
        []
      end

    (generated ++ paired)
    |> Enum.uniq_by(& &1.id)
    |> Enum.map(fn order ->
      rank =
        Enum.find(
          ranks,
          &(Map.get(&1, :item_key) == order.id and !Map.get(&1, :awaiting_first_result))
        )

      dispatch =
        rows(
          "SELECT id,outcome,detail,branch_name,created_at,CAST((julianday('now')-julianday(created_at))*86400 AS INTEGER) FROM work_dispatch WHERE item_id=? AND domain_id=? ORDER BY id DESC LIMIT 1",
          [order.id, domain && domain.id],
          ~w(id outcome detail branch_name created_at elapsed_seconds)a
        )
        |> List.first()

      outcome = TournamentUi.ExecutionOutcome.for_dispatch(dispatch, order.id)
      review = if dispatch, do: latest_review(dispatch.id)

      activity =
        if dispatch do
          rows(
            "SELECT created_at,substr(body,-1600) FROM agent_output WHERE branch_name=? ORDER BY id DESC LIMIT 1",
            [dispatch.branch_name],
            ~w(at body)a
          )
          |> List.first()
        end

      executing? =
        dispatch && worker && dispatch.outcome == "claimed" &&
          (dispatch.created_at >= worker.started_at ||
             (activity && activity.at >= worker.started_at))

      branch = branch_for(order.id, domain && domain.id)

      pr = if branch, do: pull_request(branch.id)

      Map.merge(order, %{
        pr: pr,
        dispatch: dispatch,
        outcome: outcome,
        review: review,
        activity: activity,
        worker: if(executing?, do: worker),
        status:
          cond do
            pr && pr.state == "complete" -> "Pull request opened"
            review && review.decision == "close" -> "Review closed"
            review && review.decision == "route" -> "Handed off"
            review && review.decision == "followup" -> "Follow-up created"
            branch -> branch.status
            dispatch && executing? -> "Agent running"
            dispatch && dispatch.outcome == "claimed" && worker -> "Waiting for execution"
            dispatch && dispatch.outcome == "claimed" -> "Waiting for agent heartbeat"
            outcome -> outcome.title
            dispatch && dispatch.outcome == "failed" -> "Agent failed"
            dispatch && dispatch.outcome == "routed-to-human" -> "Needs human attention"
            rank -> "Priority #{rank.rank}"
            true -> "Awaiting priority"
          end,
        rank: rank,
        branch: branch
      })
    end)
    |> Enum.sort_by(fn order ->
      rank = order.rank
      {if(rank, do: 0, else: 1), if(rank, do: rank.rank, else: 0), order.id}
    end)
    |> Kernel.++(historical)
    |> consolidate_orders(campaign.id)
  end

  defp source_identity(order) do
    ref = order.payload["source_ref"] || get_in(order.payload, ["work_order", "source_ref"])

    if is_binary(ref) && String.starts_with?(ref, "campaign:") &&
         String.contains?(ref, "/finding/") do
      ref
    else
      execution = Map.get(order, :execution)
      (execution && execution.origin_item_id) || order.id
    end
  end

  defp consolidate_orders(orders, campaign_id) do
    selected =
      rows(
        "SELECT s.item_id FROM campaign_automation_selection s JOIN campaign_automation_run r ON r.id=s.run_id WHERE r.campaign_id=?",
        [campaign_id],
        [:id]
      )
      |> MapSet.new(& &1.id)

    dropped =
      rows(
        "SELECT json_extract(detail_json,'$.origin_item_id'),json_extract(detail_json,'$.reason') FROM campaign_loop_activity WHERE campaign_id=? AND event_type='work_order_dropped' ORDER BY id",
        [campaign_id],
        [:item, :reason]
      )
      |> Map.new(&{&1.item, &1.reason})

    orders
    |> Enum.group_by(&source_identity/1)
    |> Enum.map(fn {_source, attempts} ->
      original = Enum.find(attempts, &MapSet.member?(selected, &1.id)) || hd(attempts)
      executions = Enum.filter(attempts, &(Map.get(&1, :execution) != nil))
      latest = Enum.max_by(executions, & &1.execution.id, fn -> original end)

      current =
        Map.merge(
          original,
          Map.take(latest, [
            :execution,
            :outcome,
            :branch,
            :pr,
            :status,
            :worker,
            :activity,
            :lane,
            :dispatch,
            :review
          ])
        )

      current =
        if reason = Map.get(dropped, original.id) do
          Map.merge(current, %{
            status: "Dropped from execution",
            outcome: %{
              kind: :dropped,
              title: "Dropped from execution",
              message: reason,
              next:
                "Report and attempt history retained. The upstream issue has not been closed; no further execution is scheduled."
            }
          })
        else
          current
        end

      Map.merge(current, %{
        id: original.id,
        rank: original.rank,
        aliases: Enum.map(attempts, & &1.id),
        attempts: attempts,
        priority_selected: Enum.any?(attempts, &MapSet.member?(selected, &1.id))
      })
    end)
    |> Enum.sort_by(fn order ->
      {if(order.rank, do: order.rank.rank, else: 999_999), order.id}
    end)
  end

  def priority_needed?(pair, orders) do
    selected =
      orders
      |> Enum.filter(&Map.get(&1, :priority_selected, false))
      |> Enum.flat_map(&Map.get(&1, :aliases, [&1.id]))
      |> MapSet.new()

    payload = pair.trace_payload

    not (MapSet.member?(selected, payload["item_a"]) &&
           MapSet.member?(selected, payload["item_b"]))
  end

  def branch_for(item, domain_id) do
    rows(
      "SELECT b.id,b.status FROM work_dispatch d JOIN fix_branch b ON b.id=d.fix_branch_id WHERE d.item_id=? AND d.domain_id=? ORDER BY d.id DESC LIMIT 1",
      [item, domain_id],
      ~w(id status)a
    )
    |> List.first()
  end

  def trajectory(campaign, %{attempts: attempts}) do
    attempts
    |> Enum.flat_map(&trajectory(campaign, Map.delete(&1, :attempts)))
    |> Enum.uniq_by(& &1.id)
  end

  def trajectory(campaign, order) do
    if Map.has_key?(order, :lane) do
      loop = CampaignLoop.load(campaign.id)

      logs =
        Enum.flat_map(order.lane.work_orders, fn work ->
          rows(
            "SELECT id,body,created_at FROM agent_output WHERE workorder_ref IN (?,?) ORDER BY id",
            [
              "lane-#{order.lane.id}-work-#{work.id}",
              "unresolved-ref:lane-#{order.lane.id}-work-#{work.id}"
            ],
            ~w(id body created_at)a
          )
          |> Enum.map(fn entry ->
            %{
              id: "agent-#{entry.id}",
              title: "Agent output · #{entry.created_at} UTC",
              recorded_at: entry.created_at,
              body: entry.body,
              result: nil
            }
          end)
        end)

      WorkOrderTrajectory.events(order.lane, loop.activity) ++ logs
    else
      run = CampaignAutomation.latest(campaign.name)

      dispatches =
        if run do
          rows(
            "SELECT w.id,w.branch_name,w.outcome,w.detail,w.created_at,w.work_type,w.refusal_id,r.detail FROM work_dispatch w LEFT JOIN work_type_refusal r ON r.id=w.refusal_id WHERE w.item_id=? AND w.domain_id=? ORDER BY w.id",
            [order.id, run.domain_id],
            ~w(id branch_name status detail created_at work_type refusal_id refusal_detail)a
          )
        else
          []
        end

      dispatch_events =
        Enum.map(dispatches, fn d ->
          %{
            id: "dispatch-#{d.id}",
            title: "Dispatch ##{d.id} · #{d.status} · #{d.created_at} UTC",
            recorded_at: d.created_at,
            body:
              if(Map.get(order, :outcome) && order.dispatch.id == d.id,
                do:
                  Enum.join(
                    [
                      order.outcome.title,
                      order.outcome.message,
                      order.outcome.next,
                      "Original harness error (historical): " <> (d.detail || "")
                    ],
                    "\n\n"
                  ),
                else: dispatch_explanation(d)
              ),
            result: nil
          }
        end)

      reviews =
        Enum.flat_map(dispatches, fn d ->
          rows(
            "SELECT r.id,r.decision,r.notes,r.evidence,r.owner_url,r.actor,r.created_at,c.name FROM work_human_review r LEFT JOIN campaign c ON c.id=r.followup_campaign_id WHERE r.dispatch_id=? ORDER BY r.id",
            [d.id],
            ~w(id decision notes evidence owner_url actor created_at followup)a
          )
          |> Enum.map(fn r ->
            %{
              id: "review-#{r.id}",
              recorded_at: r.created_at,
              title: "Human review · #{r.actor} · #{r.decision} · #{r.created_at}",
              body:
                Enum.join(
                  [
                    r.notes,
                    r.evidence,
                    r.owner_url,
                    if(r.followup, do: "/campaigns/#{r.followup}", else: "")
                  ],
                  "\n"
                ),
              result: nil
            }
          end)
        end)

      events =
        dispatch_events ++
          reviews ++
          Enum.flat_map(Enum.uniq_by(dispatches, & &1.branch_name), fn dispatch ->
            rows(
              "SELECT id,body,created_at FROM agent_output WHERE branch_name=? AND branch_name != '' AND workorder_ref=? ORDER BY id",
              [dispatch.branch_name, order.id],
              ~w(id body created_at)a
            )
            |> Enum.map(fn entry ->
              %{
                id: "agent-#{entry.id}",
                title: "Agent output · #{entry.created_at} UTC",
                recorded_at: entry.created_at,
                body: entry.body,
                result: nil
              }
            end)
          end)

      events = Enum.sort_by(events, & &1.recorded_at)

      branch = order.branch && TournamentUi.FixBranches.get_branch(order.branch.id)

      if branch do
        checks =
          Enum.map(branch.validations, fn v ->
            log =
              case TournamentUi.FixBranches.read_log(v.log_digest) do
                {:ok, value} -> (value.head || "") <> "\n" <> (value.tail || "")
                _ -> ""
              end

            %{
              id: "check-#{v.id}",
              title: TournamentUi.FixBranches.validation_summary(v),
              body: log,
              result: if(v.passed == 1, do: "PASS", else: "FAIL")
            }
          end)

        events ++
          [
            %{
              id: "patch-#{branch.id}",
              title: "Code changes",
              body: branch.diff || "",
              result: nil
            }
          ] ++ checks
      else
        events
      end
    end
  end

  defp dispatch_explanation(%{status: "routed-to-human"} = dispatch) do
    automatic? = String.starts_with?(dispatch.detail || "", "work_type ")

    Enum.reject(
      [
        if(automatic?,
          do:
            "Automatic routing: #{dispatch.work_type} is configured for human review. No agent investigation was performed by this dispatch.",
          else: "Execution was routed to human review."
        ),
        "Recorded reason: #{dispatch.refusal_detail || dispatch.detail}",
        if(dispatch.refusal_id, do: "Routing record: ##{dispatch.refusal_id}"),
        if(automatic?,
          do:
            "Next step: inspect the source evidence below, reproduce the reported problem, and identify the owning repository. Record findings or create a clarified follow-up for implementation.",
          else:
            "Next step: inspect the recorded agent output and checks, resolve the recorded blocker, then record findings or create a clarified follow-up."
        ),
        "This routing event is not a completed investigation or a verified fix."
      ],
      &is_nil/1
    )
    |> Enum.join("\n\n")
  end

  defp dispatch_explanation(dispatch), do: dispatch.detail

  def latest_review(dispatch_id) do
    rows(
      "SELECT r.id,r.decision,r.notes,r.evidence,r.owner_url,c.name FROM work_human_review r LEFT JOIN campaign c ON c.id=r.followup_campaign_id WHERE r.dispatch_id=? ORDER BY r.id DESC LIMIT 1",
      [dispatch_id],
      ~w(id decision notes evidence owner_url followup)a
    )
    |> List.first()
  end

  def work_group(order) do
    cond do
      String.starts_with?(order.status, "Stopped at ") ->
        :review

      order.status in [
        "Needs human attention",
        "Stopped at 60 turns",
        "No patch produced",
        "Investigation recorded · no fix yet",
        "Findings need review",
        "Agent failed",
        "Agent stuck",
        "failed",
        "refuted",
        "Waiting for agent heartbeat"
      ] ->
        :review

      order.status in ["Agent running", "validating"] ->
        :active

      order.status in [
        "Pull request opened",
        "Review closed",
        "Dropped from execution",
        "Closed upstream",
        "Handed off",
        "Follow-up created",
        "shipped"
      ] ->
        :complete

      order.status == "authored" && Map.get(order, :branch) &&
          rows(
            "SELECT id FROM unity_validation_job WHERE fix_branch_id=? AND state='running' LIMIT 1",
            [order.branch.id],
            [:id]
          ) != [] ->
        :active

      order.status in ["validated", "authored"] ->
        :review

      true ->
        :queued
    end
  end

  def pull_request(branch_id) do
    rows(
      "SELECT id,state,url,error FROM work_order_pr WHERE fix_branch_id=? ORDER BY id DESC LIMIT 1",
      [branch_id],
      ~w(id state url error)a
    )
    |> List.first()
  end

  def campaign_agents(nil), do: []

  def campaign_agents(campaign) do
    rows("SELECT id FROM campaign_automation_run WHERE campaign_id=?", [campaign.id], [:id])
    |> Enum.flat_map(fn run -> Enum.map(agents(run), &Map.put(&1, :run_id, run.id)) end)
  end

  def agents(nil), do: []

  def agents(run) do
    rows(
      "SELECT id,actor,created_at,(SELECT MIN(started.created_at) FROM campaign_automation_worker_lease_event started WHERE started.run_id=e.run_id AND started.lease_id=e.lease_id AND started.state='claimed') FROM campaign_automation_worker_lease_event e WHERE run_id=? AND id=(SELECT MAX(id) FROM campaign_automation_worker_lease_event WHERE run_id=?) AND state IN ('claimed','heartbeat') AND julianday(lease_expires_at)>julianday('now')",
      [run.id, run.id],
      ~w(id actor heartbeat started_at)a
    )
  end

  def write(action, data, scope) do
    case TournamentUi.Accounts.Scope.from_session(TournamentUi.Accounts.Scope.to_session(scope)) do
      {:ok, verified} ->
        # A temporary input file avoids shell interpolation and argv-size limits.
        path =
          Path.join(System.tmp_dir!(), "project-flow-#{System.unique_integer([:positive])}.json")

        File.write!(path, Jason.encode!(%{action: action, data: data}))
        File.chmod!(path, 0o600)

        try do
          {output, status} =
            System.cmd("python3", ["-m", "bin.project_flow", path],
              cd: TournamentUi.Paths.repo_root(),
              env: TournamentUi.Accounts.Scope.command_env(verified),
              stderr_to_stdout: true
            )

          case {status, Jason.decode(String.trim(output))} do
            {0, {:ok, result}} -> {:ok, result}
            {_, {:ok, %{"error" => reason}}} -> {:error, reason}
            _ -> {:error, String.slice(output, -1500, 1500)}
          end
        after
          File.rm(path)
        end

      _ ->
        {:error, "Sign in again to continue"}
    end
  end

  def allowed?(_campaign, %Scope{} = scope) do
    match?({:ok, _}, Scope.from_session(Scope.to_session(scope)))
  end

  def allowed?(_, _), do: false

  defp rows(sql, params, keys, json \\ []), do: Db.rows(Db.query(sql, params), keys, json)
end
