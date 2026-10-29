defmodule TournamentUi.CampaignLoopTest do
  use ExUnit.Case, async: false
  import TournamentUi.TestSeed, except: [sql!: 2]

  alias TournamentUi.CampaignLoop

  @schema Path.expand("../../../bin/judgement_schema.sql", __DIR__)

  defp sql!(home, statements, opts \\ []) do
    schema = if Keyword.get(opts, :schema, false), do: @schema, else: ""

    {out, status} =
      System.cmd(
        "python3",
        [
          "-c",
          """
          import sqlite3, sys
          db = sqlite3.connect(sys.argv[1])
          if sys.argv[2]:
              db.executescript(open(sys.argv[2]).read())
          db.executescript(sys.argv[3])
          db.commit()
          """,
          Path.join(home, "judgements.db"),
          schema,
          statements
        ],
        stderr_to_stdout: true
      )

    assert status == 0, "sql failed: #{out}"
  end

  defp seed!(home) do
    sql!(
      home,
      """
      INSERT INTO project (id, name) VALUES (1, 'unity-explorer');
      INSERT INTO campaign (id, project_id, name, kind, base_commit)
      VALUES (10, 1, 'bugsweep-sep4', 'bugsweep', 'abc123');

      INSERT INTO campaign_loop_lane
        (id, campaign_id, finding_id, lane_key, title, assignee, status,
         max_review_rounds, current_round, standing_points, standing_played,
         standing_rank, source_pin, current_content_digest, created_at, updated_at)
      VALUES
        (100, 10, NULL, 'dead-cancellation-guard', 'Remove dead cancellation guard',
         'alice', 'repair', 3, 2, 9, 3, 1, 'abc123', 'digest-r2',
         '2026-09-04 09:00:00', '2026-09-04 10:00:00'),
        (101, 10, NULL, 'scene-load-race', 'Pin the scene-load race',
         'bob', 'ready_for_union', 3, 1, 6, 3, 2, 'abc123', 'digest-ready',
         '2026-09-04 09:01:00', '2026-09-04 10:01:00');

      INSERT INTO campaign_loop_gate_spec
        (id, campaign_id, ordinal, name, gate_kind, required, command, config_json)
      VALUES
        (200, 10, 1, 'unit', 'deterministic', 1, 'mix test', '{"timeout":120}'),
        (201, 10, 2, 'review', 'llm', 1, '', '{"cohort":5}');

      INSERT INTO campaign_loop_work_order
        (id, lane_id, revision, schema_version, work_order_json, lane_contract,
         contract_digest, content_digest, created_by, provenance_json, created_at)
      VALUES
        (300, 100, 1, 1, '{"title":"first draft"}', '# Lane v1',
         'contract-v1', 'digest-r1', 'scheduler', '{"source":"standings"}',
         '2026-09-04 09:05:00'),
        (301, 100, 2, 1, '{"title":"repaired draft"}', '# Lane v2',
         'contract-v2', 'digest-r2', 'repair-agent', '{"repair_of":300}',
         '2026-09-04 10:05:00'),
        (302, 101, 1, 1, '{"title":"race draft"}', '# Race lane',
         'contract-race', 'digest-ready', 'scheduler', '{"source":"standings"}',
         '2026-09-04 09:06:00');

      -- Insert the LLM row first: the read model must still return gate order.
      INSERT INTO campaign_loop_gate_run
        (id, lane_id, work_order_id, round_no, ordinal, gate_name, gate_kind,
         verdict, output_json, provenance_json, created_at)
      VALUES
        (400, 100, 301, 2, 2, 'review', 'llm', 'FAIL',
         '{"summary":"one blocker"}', '{"model":"reviewer-v3"}',
         '2026-09-04 10:11:00'),
        (401, 100, 301, 2, 1, 'unit', 'deterministic', 'PASS',
         '{"exit_code":0}', '{"runner":"local"}',
         '2026-09-04 10:10:00');

      INSERT INTO campaign_loop_evaluation
        (id, lane_id, work_order_id, round_no, reviewer, role, verdict,
         blockers_json, rubric_name, rubric_digest, parent_evaluation_id,
         provenance_json, created_at)
      VALUES
        (500, 100, 301, 2, 'reviewer-1', 'reviewer', 'FAIL',
         '[{"code":"dead-guard","message":"guard is unreachable"}]',
         'bug-campaign', 'rubric-at-pin', NULL,
         '{"actor":"reviewer-1","source":"target-protocol","identity_source":"DT_OPERATOR","model":"reviewer-v3","pin":"abc123"}',
         '2026-09-04 10:12:00'),
        (501, 100, 301, 2, 'synthesis', 'synthesis', 'FAIL',
         '[{"code":"dead-guard","message":"remove the unreachable guard"}]',
         'bug-campaign', 'rubric-at-pin', 500,
         '{"actor":"synthesis","source":"target-protocol","identity_source":"DT_OPERATOR","cohort":[500],"pin":"abc123"}',
         '2026-09-04 10:13:00');

      INSERT INTO campaign_loop_union_gate_spec
        (id, campaign_id, ordinal, name, required, command, config_json)
      VALUES
        (550, 10, 1, 'parity-audit', 1, 'parity-audit.sh', '{}'),
        (551, 10, 2, 'union-consistency', 1, 'union-consistency.sh', '{}');

      INSERT INTO campaign_loop_union
        (id, campaign_id, revision, status, content_digest, members_json,
         created_by, provenance_json, created_at)
      VALUES
        (560, 10, 1, 'ready', 'union-digest',
         '[{"lane_id":101,"lane_key":"scene-load-race","content_digest":"digest-ready"}]',
         'lead', '{"actor":"lead","source":"scheduler"}', '2026-09-04 10:40:00');

      INSERT INTO campaign_loop_union_gate_run
        (id, union_id, ordinal, gate_name, verdict, output_json,
         provenance_json, created_at)
      VALUES
        (570, 560, 1, 'parity-audit', 'PASS', '{"exit_code":0}',
         '{"actor":"runner","source":"ci"}', '2026-09-04 10:41:00'),
        (571, 560, 2, 'union-consistency', 'PASS', '{"exit_code":0}',
         '{"actor":"runner","source":"ci"}', '2026-09-04 10:42:00');

      INSERT INTO campaign_loop_ship_approval
        (id, union_id, decision, approver, scope_json, union_digest, reason,
         provenance_json, created_at)
      VALUES
        (580, 560, 'approve', 'alice', '{"environment":"staging"}',
         'union-digest', 'reviewed together',
         '{"actor":"alice","source":"campaign-ui"}', '2026-09-04 10:43:00');

      INSERT INTO campaign_loop_validation_stamp
        (id, lane_id, work_order_id, content_digest, validated_by,
         provenance_json, created_at)
      VALUES
        (600, 100, 300, 'digest-r1', 'windows-1', '{"run":"old-validation"}',
         '2026-09-04 09:20:00'),
        (601, 101, 302, 'digest-ready', 'windows-1', '{"run":"green-42"}',
         '2026-09-04 09:21:00');

      INSERT INTO campaign_loop_member
        (campaign_id, user_id, role, notifications, joined_at)
      VALUES
        (10, 'alice', 'owner', 1, '2026-09-04 08:00:00'),
        (10, 'bob', 'editor', 0, '2026-09-04 08:01:00');
      INSERT INTO campaign_loop_presence
        (campaign_id, user_id, state, context_json, last_seen_at)
      VALUES
        (10, 'alice', 'active', '{"lane_id":100}', datetime('now'));

      INSERT INTO campaign_loop_assignment
        (id, lane_id, assignee, assigned_by, provenance_json, created_at)
      VALUES
        (700, 100, 'bob', 'scheduler', '{"reason":"initial"}',
         '2026-09-04 09:02:00'),
        (701, 100, 'alice', 'lead', '{"reason":"repair owner"}',
         '2026-09-04 10:02:00');

      INSERT INTO campaign_loop_activity
        (id, campaign_id, lane_id, actor, event_type, detail_json,
         provenance_json, created_at)
      VALUES
        (800, 10, 100, 'alice', 'lane.repair_started', '{"round":2}',
         '{"command":"repair"}', '2026-09-04 10:20:00'),
        (801, 10, 101, 'bob', 'lane.ready', '{"round":1}',
         '{"command":"stamp"}', '2026-09-04 10:21:00');

      INSERT INTO campaign_loop_comment
        (id, campaign_id, lane_id, evaluation_id, author, body,
         provenance_json, created_at)
      VALUES
        (900, 10, NULL, NULL, 'lead', 'Campaign-wide note',
         '{"surface":"campaign"}', '2026-09-04 10:22:00'),
        (901, 10, 100, 501, 'alice', 'Taking this blocker',
         '{"surface":"evaluation"}', '2026-09-04 10:23:00');

      INSERT INTO campaign_loop_notification
        (id, campaign_id, recipient, activity_id, kind, status, created_at, read_at)
      VALUES
        (1000, 10, 'alice', 800, 'assignment', 'read',
         '2026-09-04 10:24:00', '2026-09-04 10:25:00'),
        (1001, 10, 'alice', 801, 'lane_ready', 'unread',
         '2026-09-04 10:26:00', NULL),
        (1002, 10, 'bob', 800, 'comment', 'unread',
         '2026-09-04 10:27:00', NULL);
      """,
      schema: true
    )
  end

  setup do
    home = tmp_home!("dt-campaign-loop")
    previous_home = System.get_env("DATA_TOURNAMENTS_HOME")

    on_exit(fn ->
      File.rm_rf(home)

      if previous_home do
        System.put_env("DATA_TOURNAMENTS_HOME", previous_home)
      else
        System.delete_env("DATA_TOURNAMENTS_HOME")
      end
    end)

    {:ok, home: home}
  end

  test "corrected execution shows active state and only its own agent logs", %{home: home} do
    seed!(home)
    System.put_env("DATA_TOURNAMENTS_HOME", home)

    sql!(home, """
    CREATE TABLE campaign_lane_execution (id INTEGER, lane_id INTEGER, state TEXT, origin_item_id TEXT, fix_branch_id INTEGER, detail TEXT NOT NULL DEFAULT '');
    INSERT INTO campaign_lane_execution(id,lane_id,state,origin_item_id,fix_branch_id) VALUES (1,100,'authoring','original-item',NULL);
    INSERT INTO agent_output(branch_name,workorder_ref,body) VALUES
      ('corrected','unresolved-ref:lane-100-work-301','Actual agent progress'),
      ('other','lane-101-work-302','Other work order');
    """)

    campaign = TournamentUi.ProjectFlow.campaign("bugsweep-sep4")
    order = Enum.find(TournamentUi.ProjectFlow.orders(campaign), &(&1.id == "lane-100"))
    assert order.status == "Waiting for agent heartbeat"
    assert TournamentUi.ProjectFlow.work_group(order) == :review

    logs =
      TournamentUi.ProjectFlow.trajectory(campaign, order)
      |> Enum.filter(&String.starts_with?(&1.id, "agent-"))

    assert Enum.map(logs, & &1.body) == ["Actual agent progress"]
    sql!(home, "UPDATE campaign_lane_execution SET state='authored'")
    completed = Enum.find(TournamentUi.ProjectFlow.orders(campaign), &(&1.id == "lane-100"))
    assert completed.status == "Investigation recorded · no fix yet"
    assert TournamentUi.ProjectFlow.work_group(completed) == :review
  end

  test "corrected compiler jobs remain visible from their campaign and original work order", %{
    home: home
  } do
    seed!(home)
    System.put_env("DATA_TOURNAMENTS_HOME", home)
    python!(home, "from bin import unity_validation; unity_validation.init()")

    sql!(home, """
    CREATE TABLE campaign_lane_execution (id INTEGER, lane_id INTEGER, state TEXT, origin_item_id TEXT, fix_branch_id INTEGER, detail TEXT NOT NULL DEFAULT '');
    INSERT INTO fix_branch(id,repo_path,branch_name,base_sha,head_sha,workorder_ref)
    VALUES (1,'/repo','corrected',printf('%040d',1),printf('%040d',2),'unresolved-ref:lane-100-work-301');
    INSERT INTO campaign_lane_execution(id,lane_id,state,origin_item_id,fix_branch_id) VALUES (1,100,'authored','original-item',1);
    INSERT INTO unity_validation_job(id,fix_branch_id,head_sha,base_sha,platform,environment_digest,state)
    VALUES(1,1,printf('%040d',2),printf('%040d',1),'windows','test','running');
    """)

    campaign = TournamentUi.ProjectFlow.campaign("bugsweep-sep4")
    order = Enum.find(TournamentUi.ProjectFlow.orders(campaign), &(&1.id == "lane-100"))
    assert order.status == "authored"
    assert TournamentUi.ProjectFlow.work_group(order) == :active

    for selection <- [nil, order, %{id: "original-item"}] do
      assert [%{id: 1, state: "running"}] =
               TournamentUi.ProjectFlow.unity_jobs(selection, campaign)
    end

    assert [] == TournamentUi.ProjectFlow.unity_jobs(nil, %{id: 999})
    assert [] == TournamentUi.ProjectFlow.unity_jobs(%{id: "other-item"}, campaign)
  end

  test "assembles scheduler evidence and multiplayer state with provenance", %{home: home} do
    seed!(home)

    loop = CampaignLoop.load(10, "alice")

    assert loop.summary == %{
             lane_count: 2,
             status_counts: %{"ready_for_union" => 1, "repair" => 1},
             fresh_count: 1,
             blocked_count: 1,
             ready_for_union_count: 1
           }

    assert Enum.map(loop.lanes, & &1.lane_key) == [
             "dead-cancellation-guard",
             "scene-load-race"
           ]

    [repair, ready] = loop.lanes
    assert repair.assignee == "alice"
    assert repair.current_round == 2
    assert repair.work_order.revision == 2
    assert repair.work_order.work_order["title"] == "repaired draft"
    assert repair.work_order.lane_contract == "# Lane v2"
    assert repair.work_order.provenance == %{"repair_of" => 300}
    assert Enum.map(repair.work_orders, & &1.revision) == [1, 2]

    assert Enum.map(repair.gate_specs, &{&1.ordinal, &1.gate_kind}) == [
             {1, "deterministic"},
             {2, "llm"}
           ]

    assert Enum.map(repair.gate_attempts, &{&1.ordinal, &1.gate_name}) == [
             {1, "unit"},
             {2, "review"}
           ]

    assert hd(repair.gate_attempts).output == %{"exit_code" => 0}
    assert hd(repair.gate_attempts).provenance == %{"runner" => "local"}

    assert Enum.map(repair.evaluations, & &1.role) == ["reviewer", "synthesis"]
    assert repair.reviews == repair.evaluations
    assert List.last(repair.evaluations).rubric_digest == "rubric-at-pin"
    assert List.last(repair.evaluations).provenance["pin"] == "abc123"
    assert List.last(repair.evaluations).provenance["actor"] == "synthesis"

    assert repair.blockers == [
             %{"code" => "dead-guard", "message" => "remove the unreachable guard"}
           ]

    refute repair.fresh?
    assert repair.validation_stamp.content_digest == "digest-r1"
    assert Enum.map(repair.assignments, & &1.assignee) == ["bob", "alice"]
    assert [%{id: 901, evaluation_id: 501}] = repair.comments

    assert ready.fresh?
    assert ready.validation_stamp.provenance == %{"run" => "green-42"}

    assert Enum.map(loop.activity, & &1.id) == [800, 801]
    assert hd(loop.activity).detail == %{"round" => 2}
    assert hd(loop.activity).provenance == %{"command" => "repair"}
    assert Enum.map(loop.comments, & &1.id) == [900, 901]

    assert [alice, bob] = loop.collaborators
    assert alice.user_id == "alice"
    assert alice.notifications?
    assert alice.presence.state == "active"
    assert alice.presence.context == %{"lane_id" => 100}
    refute bob.notifications?
    assert bob.presence == nil

    assert Enum.map(loop.notifications, & &1.id) == [1001, 1000]
    assert loop.unread_count == 1
    refute hd(loop.notifications).read?
    assert Enum.map(CampaignLoop.notifications_for(10, "bob"), & &1.id) == [1002]

    assert Enum.map(loop.union_gate_specs, & &1.name) == [
             "parity-audit",
             "union-consistency"
           ]

    assert [%{id: 560, status: "ready"} = union] = loop.unions
    assert loop.latest_union.id == 560
    assert union.fresh?

    assert Enum.map(union.gate_attempts, &{&1.gate_name, &1.verdict}) == [
             {"parity-audit", "PASS"},
             {"union-consistency", "PASS"}
           ]

    assert [%{approver: "alice", decision: "approve"}] = union.approvals
  end

  test "presence expires and stale union membership is derived fail-closed", %{home: home} do
    seed!(home)

    sql!(home, """
    UPDATE campaign_loop_presence
    SET last_seen_at = datetime('now', '-61 seconds')
    WHERE campaign_id = 10 AND user_id = 'alice';
    UPDATE campaign_loop_lane
    SET current_content_digest = 'digest-changed-after-union'
    WHERE id = 101;
    """)

    loop = CampaignLoop.load(10, "alice")
    alice = Enum.find(loop.collaborators, &(&1.user_id == "alice"))

    assert alice.presence.state == "offline"
    refute loop.latest_union.fresh?
  end

  test "each absent optional table degrades independently", %{home: home} do
    sql!(home, """
    CREATE TABLE campaign_loop_lane (
      id INTEGER PRIMARY KEY,
      campaign_id INTEGER NOT NULL,
      finding_id INTEGER,
      lane_key TEXT NOT NULL,
      title TEXT NOT NULL,
      assignee TEXT NOT NULL,
      status TEXT NOT NULL,
      max_review_rounds INTEGER NOT NULL,
      current_round INTEGER NOT NULL,
      standing_points INTEGER NOT NULL,
      standing_played INTEGER NOT NULL,
      standing_rank INTEGER,
      source_pin TEXT NOT NULL,
      current_content_digest TEXT NOT NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    );
    INSERT INTO campaign_loop_lane VALUES
      (1, 44, NULL, 'only-lane', 'Visible during migration', '', 'queued',
       3, 1, 0, 0, NULL, 'pin', '', '2026-09-04', '2026-09-04');
    """)

    loop = CampaignLoop.load("44", "alice")

    assert [%{lane_key: "only-lane"} = lane] = loop.lanes
    assert lane.work_order == nil
    assert lane.work_orders == []
    assert lane.gate_specs == []
    assert lane.gate_attempts == []
    assert lane.evaluations == []
    assert lane.blockers == []
    refute lane.fresh?
    assert loop.activity == []
    assert loop.comments == []
    assert loop.collaborators == []
    assert loop.notifications == []
    assert loop.unions == []
    assert loop.latest_union == nil
  end

  test "a missing database and invalid ids return the stable empty shape" do
    expected_summary = %{
      lane_count: 0,
      status_counts: %{},
      fresh_count: 0,
      blocked_count: 0,
      ready_for_union_count: 0
    }

    assert CampaignLoop.load(99, "alice").summary == expected_summary
    assert CampaignLoop.load("not-an-id", "alice").summary == expected_summary
    assert CampaignLoop.notifications_for(99, "") == []
    assert CampaignLoop.notifications_for(99, nil) == []
    assert CampaignLoop.load(99, nil).latest_union == nil
  end

  test "recovery lanes consolidate by source and retain both attempts", %{home: home} do
    seed!(home)

    sql!(home, """
    CREATE TABLE campaign_lane_execution (id INTEGER, lane_id INTEGER, state TEXT, origin_item_id TEXT, fix_branch_id INTEGER, detail TEXT NOT NULL DEFAULT '');
    INSERT INTO campaign_lane_execution VALUES (1,100,'failed','original',NULL,'Old failure'), (2,101,'authored','original',NULL,'Investigation report');
    INSERT INTO agent_output(branch_name,workorder_ref,body) VALUES
      ('first','lane-100-work-301','First attempt evidence'),
      ('second','lane-101-work-302','Second attempt evidence');
    """)

    campaign = TournamentUi.ProjectFlow.campaign("bugsweep-sep4")
    assert [order] = TournamentUi.ProjectFlow.orders(campaign)
    assert order.execution.id == 2
    assert Enum.sort(order.aliases) == ["lane-100", "lane-101"]

    logs =
      TournamentUi.ProjectFlow.trajectory(campaign, order)
      |> Enum.filter(&String.starts_with?(&1.id, "agent-"))

    assert Enum.sort(Enum.map(logs, & &1.body)) == [
             "First attempt evidence",
             "Second attempt evidence"
           ]
  end
end
