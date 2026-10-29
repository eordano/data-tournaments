defmodule TournamentUiWeb.FlowLiveTest do
  use TournamentUiWeb.ConnCase, async: false
  import Phoenix.LiveViewTest
  import TournamentUi.TestSeed

  setup do
    previous = System.get_env("DATA_TOURNAMENTS_HOME")
    home = tmp_home!("project-flow")
    python!(home, "from bin import campaign_automation; campaign_automation.init()")

    on_exit(fn ->
      restore_env("DATA_TOURNAMENTS_HOME", previous)
      File.rm_rf!(home)
    end)

    {:ok, home: home}
  end

  test "create a project and add source material", %{conn: conn} do
    {:ok, view, _} = live(conn, "/projects")

    view
    |> form("#new-project", project: %{name: "sdk", description: "Improve callbacks"})
    |> render_submit()

    assert_redirect(view, "/projects/sdk", 10_000)
    {:ok, view, _} = live(conn, "/projects/sdk")

    view |> element("#write-feedback") |> render_click()

    view
    |> form("#new-source",
      source: %{name: "Bug report", kind: "feedback", content: "Callback fires twice"}
    )
    |> render_submit()

    render_async(view, 10_000)
    assert has_element?(view, "#sources article h3", "Bug report")
    assert has_element?(view, "#new-campaign")
    send(view.pid, :refresh)
    view |> element("#sources button", "Bug report") |> render_click()
    assert has_element?(view, "#attached-source-preview", "Callback fires twice")
  end

  test "a signed-in nonmember can judge a generated pair and advance", %{conn: conn, home: home} do
    python!(
      home,
      """
      from bin import catalog, campaigns, domains, dbutil
      catalog.create_project(name='sdk')
      cid=campaigns.create_campaign(project='sdk',name='priority',kind='bugsweep')
      domains.create_domain(name='priority-review',description='Review',corpus_source={'kind':'inline','items':[]})
      with dbutil.connect() as c:
        did=c.execute("SELECT id FROM domain WHERE name='priority-review'").fetchone()[0]
        cfg=c.execute("SELECT id FROM job_configuration WHERE rater_type='human'").fetchone()[0]
        c.execute("INSERT INTO campaign_domain_link(campaign_id,domain_id,created_by,identity_source,source) VALUES (?,?,'test-user','test','test')",(cid,did))
        payload={'label':'R1-1','card_a':{'title':'Fix callbacks','body':'Run once'},'card_b':{'title':'Improve docs','body':'Explain callbacks'}}
        c.execute("INSERT INTO pending_judgement(config_id,tournament_db_path,match_id,trace_payload,domain_id) VALUES (?,?,?,?,?)",(cfg,'domain:'+str(did),0,json.dumps(payload),did))
        c.commit()
      """,
      langfuse_stub: true
    )

    {:ok, view, _} = live(conn, "/campaigns/priority")
    assert has_element?(view, "#priority", "Set priority")
    assert has_element?(view, "#priority-progress", "1 waiting")
    assert has_element?(view, "#priority-comparison", "Fix callbacks")
    view |> element("button[phx-value-verdict='a-wins-big']") |> render_click()
    refute has_element?(view, "#priority-comparison")
    assert has_element?(view, "#priority-progress", "1 comparisons completed")
    assert has_element?(view, "#priority-empty")
    assert has_element?(view, "#priority-queue")
    assert [["done"]] = db_query("SELECT status FROM pending_judgement")
  end

  test "pick an existing Lore bug, preview it and attach its collected evidence", %{
    conn: conn,
    home: home
  } do
    old_catalog = System.get_env("DATA_TOURNAMENTS_SOURCE_CATALOG")
    on_exit(fn -> restore_env("DATA_TOURNAMENTS_SOURCE_CATALOG", old_catalog) end)
    path = Path.join(home, "catalog.json")
    System.put_env("DATA_TOURNAMENTS_SOURCE_CATALOG", path)

    File.write!(
      path,
      Jason.encode!(%{
        "schema" => 1,
        "collected_at" => "2026-09-16T12:00:00Z",
        "errors" => [],
        "entries" => [
          %{
            "id" => "bug-1",
            "provider" => "Lore · Sentry",
            "kind" => "bugs",
            "name" => "Callback failure",
            "locator" => "https://lore.example.com/sentry/issue/1",
            "content" => "Collected callback evidence",
            "digest" => "recorded-digest",
            "truncated" => false
          }
        ]
      })
    )

    python!(home, """
    from bin import dbutil
    with dbutil.connect() as c:
      c.execute('INSERT INTO project(name,description,metadata) VALUES (?,?,?)', ('sdk','SDK',json.dumps({'owner':'test-user'})))
      c.commit()
    """)

    {:ok, view, _} = live(conn, "/projects/sdk")

    view
    |> form("#source-picker")
    |> render_change(%{
      "source" => %{"kind" => "bugs", "provider" => "", "q" => "callback", "catalog_id" => ""}
    })

    assert has_element?(view, "#source-picker option[value='bug-1']")

    view
    |> form("#source-picker")
    |> render_change(%{
      "source" => %{
        "kind" => "bugs",
        "provider" => "Lore · Sentry",
        "q" => "",
        "catalog_id" => "bug-1"
      }
    })

    assert has_element?(view, "#source-preview", "Collected callback evidence")
    view |> form("#source-picker") |> render_submit()
    render_async(view, 10_000)
    view |> element("#sources button") |> render_click()
    assert has_element?(view, "#attached-source-preview", "Collected callback evidence")
  end

  test "generated work orders appear on refresh and open a trajectory", %{conn: conn, home: home} do
    python!(home, """
    from bin import catalog, campaigns, domains, dbutil
    catalog.create_project(name='sdk')
    cid=campaigns.create_campaign(project='sdk',name='callbacks',kind='bugsweep')
    did=domains.create_domain(name='callbacks-review',description='Review',corpus_source={'kind':'inline','items':[]})
    with dbutil.connect() as c:
      did=c.execute("SELECT id FROM domain WHERE name='callbacks-review'").fetchone()[0]
      c.execute("INSERT INTO campaign_domain_link(campaign_id,domain_id,created_by,identity_source,source) VALUES (?,?,'test-user','test','test')",(cid,did))
      c.commit()
    """)

    {:ok, view, _} = live(conn, "/campaigns/callbacks")
    refute has_element?(view, "#orders a")

    python!(home, """
    from bin import dbutil
    with dbutil.connect() as c:
      did=c.execute("SELECT id FROM domain WHERE name='callbacks-review'").fetchone()[0]
      c.execute("INSERT INTO generated_work_order(domain_id,item_id,payload) VALUES (?, 'order-1', ?)",(did,json.dumps({'title':'Fix callbacks','body':'Run once'})))
      c.commit()
    """)

    send(view.pid, :refresh)
    assert has_element?(view, "#orders a", "Fix callbacks")
    {:ok, detail, _} = live(conn, "/campaigns/callbacks/work-orders/order-1")
    assert has_element?(detail, "#work-order-state", "Awaiting priority")
    assert has_element?(detail, "#trajectory")
  end

  test "native compiler jobs expose their running status and logs", %{conn: conn, home: home} do
    python!(home, """
    from bin import catalog, dbutil, unity_validation
    catalog.create_project(name='unity-explorer')
    unity_validation.init()
    with dbutil.connect() as c:
      c.execute("INSERT INTO fix_branch(id,repo_path,branch_name,base_sha,head_sha) VALUES(1,'/repo','pool-verification',?,?)",('a'*40,'a'*40))
      c.execute("INSERT INTO unity_validation_job(id,fix_branch_id,head_sha,base_sha,platform,environment_digest,state,worker_id,log_tail) VALUES(1,1,?,?,'windows',?,'running','windows-1','Compiler progress')",('a'*40,'a'*40,'b'*64))
    """)

    {:ok, view, _} = live(conn, "/projects/unity-explorer?unity_job=1")
    assert has_element?(view, "#unity-job-list a[href='/projects/unity-explorer?unity_job=1']")
    assert has_element?(view, "#unity-job-list .status-pill", "running")
    assert has_element?(view, "#unity-job-log pre", "Compiler progress")
  end

  test "verified turn limits replace legacy empty-diff explanations and retain review actions", %{
    conn: conn,
    home: home
  } do
    python!(
      home,
      """
      from tests.test_human_review import seed_review
      from bin import dbutil,campaign_vm_agent
      seed_review()
      with dbutil.connect() as c:
          c.execute("INSERT INTO work_dispatch(domain_id,dispatch_key,item_id,workorder_ref,destination,outcome,detail,branch_name) SELECT domain_id,?,'review-item','review-item','human-queue','routed-to-human','AuthoringError: EMPTY diff','campaign/timeout' FROM work_dispatch WHERE item_id='review-item'", ('f'*64,))
      campaign_vm_agent._store_log('review-item', '⚠ Iteration budget reached (60/60) — response may be incomplete' + chr(10))
      """,
      langfuse_stub: true
    )

    {:ok, view, _} = live(conn, "/campaigns/review-campaign/work-orders/review-item")
    assert has_element?(view, "#work-order-state", "Stopped at 60 turns")
    assert has_element?(view, "#execution-next-step", "Automatic retry is disabled")
    assert has_element?(view, "#legacy-execution-error", "EMPTY diff")
    assert has_element?(view, "#human-review-form")

    view
    |> form("#human-review-form",
      review: %{
        decision: "note",
        notes: "Need a smaller reproduction",
        evidence: "60-turn transcript",
        expected_review_id: "0"
      }
    )
    |> render_submit()

    render_async(view, 10_000)
    assert has_element?(view, "#latest-review", "Need a smaller reproduction")
  end

  test "human handoffs have recorded decisions and active work has a trajectory", %{
    conn: conn,
    home: home
  } do
    python!(home, "from tests.test_human_review import seed_review; seed_review()",
      langfuse_stub: true
    )

    {:ok, view, _} = live(conn, "/campaigns/review-campaign")
    assert has_element?(view, "#running-now a", "Fix callback")
    assert has_element?(view, "#active-orders pre", "Reading callback code")
    assert has_element?(view, "#human-review-queue a", "Investigate callbacks")
    {:ok, order, _} = live(conn, "/campaigns/review-campaign/work-orders/review-item")
    assert has_element?(order, "#human-review-form")
    assert has_element?(order, "#agent-logs-empty", "without starting a coding agent")
    assert has_element?(order, "#agent-trajectory #trajectory", "routed-to-human")
    assert has_element?(order, "#trajectory", "not a completed investigation")

    {:ok, active, _} = live(conn, "/campaigns/review-campaign/work-orders/active-item")
    assert has_element?(active, "#agent-trajectory pre", "Reading callback code")
    assert has_element?(active, "#agent-turns", "Reading callback code")
    refute has_element?(active, "#agent-logs-empty")
    refute has_element?(active, "#agent-logs[open]")
    refute has_element?(active, "#trajectory", "Reading callback code")
    assert has_element?(active, "#agent-logs a[href^='#agent_logs-agent-']")

    python!(
      home,
      """
      from bin.branch_author import _AgentOutputLedger
      ledger = _AgentOutputLedger('campaign/active', 'active-item')
      ledger.write('\\x1b[3')
      ledger.write('2mRegression checks passed\\x1b[0m')
      """,
      langfuse_stub: true
    )

    send(active.pid, :refresh)
    assert has_element?(active, "#agent-logs pre", "Regression checks passed")

    assert has_element?(
             active,
             "#agent-turns .terminal-output span[style='color:#0dbc79']",
             "Regression checks passed"
           )

    order
    |> form("#human-review-form",
      review: %{
        decision: "note",
        notes: "Need an isolated reproduction",
        evidence: "",
        expected_review_id: "0"
      }
    )
    |> render_submit()

    render_async(order, 10_000)
    assert has_element?(order, "#latest-review", "Need an isolated reproduction")
    assert has_element?(order, "#human-review-form")
    [[review_id]] = db_query("SELECT id FROM work_human_review ORDER BY id DESC LIMIT 1")

    order |> form("#human-review-form", review: %{decision: "route"}) |> render_change()

    order
    |> form("#human-review-form",
      review: %{
        decision: "route",
        notes: "Scene-owned defect",
        evidence: "Reproduced only in this scene",
        owner_url: "https://github.com/example/scene/issues/9",
        expected_review_id: to_string(review_id)
      }
    )
    |> render_submit()

    render_async(order, 10_000)
    refute has_element?(order, "#human-review-form")

    assert has_element?(
             order,
             "#latest-review a[href='https://github.com/example/scene/issues/9']"
           )

    assert has_element?(order, "#trajectory", "Scene-owned defect")
    send(view.pid, :refresh)
    assert has_element?(view, "#complete-orders a", "Investigate callbacks")
  end

  test "review input survives live refresh", %{conn: conn, home: home} do
    python!(home, "from tests.test_human_review import seed_review; seed_review()",
      langfuse_stub: true
    )

    {:ok, view, _} = live(conn, "/campaigns/review-campaign/work-orders/review-item")

    view
    |> form("#human-review-form")
    |> render_change(%{
      "review" => %{
        "decision" => "note",
        "notes" => "Unsubmitted findings",
        "evidence" => "",
        "owner_url" => "",
        "expected_review_id" => "0"
      }
    })

    send(view.pid, :refresh)
    assert has_element?(view, "#human-review-form textarea", "Unsubmitted findings")
    assert [] == db_query("SELECT id FROM work_human_review")
  end

  test "a live scheduler does not make an older abandoned claim look active", %{
    conn: conn,
    home: home
  } do
    python!(
      home,
      """
      from tests.test_human_review import seed_review
      from bin import dbutil
      seed_review()
      with dbutil.connect() as c:
        c.execute("INSERT INTO campaign_automation_worker_lease_event(run_id,lease_id,state,lease_expires_at,actor,source,created_at) SELECT run_id,?,'claimed',datetime('now','+1 hour'),'new-worker','test',datetime('now','+1 minute') FROM campaign_automation_worker_lease_event LIMIT 1",('f'*32,))
      """,
      langfuse_stub: true
    )

    {:ok, view, _} = live(conn, "/campaigns/review-campaign")
    refute has_element?(view, "#active-orders a", "Fix callback")
    assert has_element?(view, "#orders", "Waiting for execution")
  end

  test "work order exposes only its linked frozen source report", %{conn: conn, home: home} do
    python!(
      home,
      """
      from tests.test_human_review import seed_review
      from bin import dbutil
      seed_review()
      with dbutil.connect() as c:
        cid=c.execute("SELECT id FROM campaign WHERE name='review-campaign'").fetchone()[0]
        pid=c.execute("SELECT project_id FROM campaign WHERE id=?",(cid,)).fetchone()[0]
        did=c.execute("SELECT domain_id FROM campaign_domain_link WHERE campaign_id=?",(cid,)).fetchone()[0]
        url='https://github.com/example/repo/issues/10100'
        report={'title':'Original crash report','body':'Sentry: [Q7G](https://org.sentry.io/issues/111/)\\n\\n```\\nNullReferenceException at System__14.cpp:7122\\n```','state':'open','created_at':'2026-09-15T03:48:09Z','html_url':url,'labels':[{'name':'bug'}]}
        sid=c.execute("INSERT INTO source(project_id,name,kind,locator,config) VALUES (?,'Crash','issues',?,'{}')",(pid,url)).lastrowid
        snapshot={'name':'Crash','locator':'https://forge.example/repo/issues/10100','content':json.dumps(report),'collected_at':'2026-09-16T17:05:39Z'}
        c.execute('INSERT INTO campaign_source_snapshot VALUES (?,?,?)',(cid,sid,json.dumps(snapshot)))
        c.execute("INSERT INTO finding(campaign_id,slug,title,root_cause,tracking_links) VALUES (?,'github-10100','Crash','Original finding',?)",(cid,json.dumps([url])))
        for item,ref in [('evidence-order','campaign:review-campaign/finding/github-10100'),('wrong-campaign','campaign:other-campaign/finding/github-10100')]:
          c.execute('INSERT INTO generated_work_order(domain_id,item_id,payload) VALUES (?,?,?)',(did,item,json.dumps({'title':'Generated plan','body':'An agent should investigate','source_ref':ref})))
      """,
      langfuse_stub: true
    )

    {:ok, view, _} = live(conn, "/campaigns/review-campaign/work-orders/evidence-order")
    assert has_element?(view, "#source-evidence h3", "Original crash report")
    assert has_element?(view, "#source-evidence", "2026-09-16T17:05:39Z")
    assert has_element?(view, "#source-evidence", "Issue status when collected: open")

    assert has_element?(
             view,
             "#source-evidence a[href='https://github.com/example/repo/issues/10100']"
           )

    assert has_element?(
             view,
             "#source-evidence a[href='https://forge.example/repo/issues/10100']"
           )

    assert has_element?(
             view,
             "#source-evidence a[href='https://org.sentry.io/issues/111/']"
           )

    assert has_element?(view, "#source-evidence pre", "System__14.cpp:7122")
    refute has_element?(view, "#source-evidence a[href='https://github.com/example/repo']")
    {:ok, other, _} = live(conn, "/campaigns/review-campaign/work-orders/wrong-campaign")
    refute has_element?(other, "#source-evidence article")
    assert has_element?(other, "#source-evidence-empty")
  end

  test "a stopped lane shows the failure and the next step", %{conn: conn, home: home} do
    python!(
      home,
      """
      import os
      from tests.test_human_review import seed_review
      from tests.test_campaign_loop import _work_order
      from bin import campaign_loop, lane_execution, dbutil
      seed_review()
      os.environ['DT_OPERATOR']='test-user'
      campaign_loop.add_member('review-campaign','test-user',role='owner',actor='test-user')
      lane=campaign_loop.schedule_work_order('review-campaign','stuck-lane',_work_order(),actor='test-user',provenance={'source':'test'})
      lane_execution.init()
      with dbutil.connect() as c:
          run=c.execute('SELECT id FROM campaign_automation_run LIMIT 1').fetchone()[0]
          c.execute("INSERT INTO campaign_lane_execution(run_id,origin_item_id,lane_id,work_order_id,state,detail) VALUES (?,'review-item',?,?,'failed',?)",(run,lane['id'],lane['work_order']['id'],'AuthoringError: microVM agent stuck: read_file failed 5 times with identical arguments; log sha256:'+'a'*64))
      """,
      langfuse_stub: true
    )

    [[lane_id]] = db_query("SELECT id FROM campaign_loop_lane WHERE lane_key='stuck-lane'")
    {:ok, view, _} = live(conn, "/campaigns/review-campaign/work-orders/lane-#{lane_id}")
    assert has_element?(view, "#work-order-state", "Agent stuck")
    assert has_element?(view, "#lane-execution-outcome", "read_file failed 5 times")
    assert has_element?(view, "#lane-execution-outcome", "Review the tool failure")
    assert has_element?(view, "#lane-stop-evidence")
  end

  test "regenerated issue plans share one queue entry and old URLs still open", %{
    conn: conn,
    home: home
  } do
    python!(home, """
    from bin import catalog, campaigns, domains, dbutil
    catalog.create_project(name='sdk')
    cid=campaigns.create_campaign(project='sdk',name='dedup',kind='bugsweep')
    domains.create_domain(name='dedup-review',description='Review',corpus_source={'kind':'inline','items':[]})
    with dbutil.connect() as c:
      did=c.execute("SELECT id FROM domain WHERE name='dedup-review'").fetchone()[0]
      c.execute("INSERT INTO campaign_domain_link(campaign_id,domain_id,created_by,identity_source,source) VALUES (?,?,'test-user','test','test')",(cid,did))
      for item,title in [('original','Fix callbacks'),('regenerated','Reworded callbacks')]:
        c.execute('INSERT INTO generated_work_order(domain_id,item_id,payload) VALUES (?,?,?)',(did,item,json.dumps({'title':title,'body':'Run once','source_ref':'campaign:dedup/finding/github-1'})))
    """)

    {:ok, view, _} = live(conn, "/campaigns/dedup")
    assert has_element?(view, "#orders > :first-child")
    refute has_element?(view, "#orders > :nth-child(3)")
    campaign = TournamentUi.ProjectFlow.campaign("dedup")
    assert [order] = TournamentUi.ProjectFlow.orders(campaign)
    assert Enum.sort(order.aliases) == ["original", "regenerated"]
    {:ok, detail, _} = live(conn, "/campaigns/dedup/work-orders/regenerated")
    assert has_element?(detail, "#work-order-state")
  end

  test "selected issues never require another priority comparison" do
    pair = %{trace_payload: %{"item_a" => "retry-a", "item_b" => "b"}}

    orders = [
      %{id: "a", aliases: ["a", "retry-a"], priority_selected: true},
      %{id: "b", aliases: ["b"], priority_selected: true}
    ]

    refute TournamentUi.ProjectFlow.priority_needed?(pair, orders)

    assert TournamentUi.ProjectFlow.priority_needed?(
             %{trace_payload: %{"item_a" => "a", "item_b" => "new"}},
             orders
           )
  end
end
