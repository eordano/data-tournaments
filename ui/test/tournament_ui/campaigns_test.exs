defmodule TournamentUi.CampaignsTest do
  use ExUnit.Case, async: false
  import TournamentUi.TestSeed

  alias TournamentUi.Campaigns

  defp seed_base!(home) do
    python!(home, """
    import bin.catalog as cat
    import bin.campaigns as camp
    cat.init()
    cat.create_project(name='unity-explorer')
    camp.create_campaign(project='unity-explorer', name='bugsweep-aug', kind='bugsweep',
                         objective='crash-class sweep', time_window='sentry 7d',
                         base_commit='abc123def456')
    camp.create_campaign(project='unity-explorer', name='release-r1', kind='release')
    """)
  end

  setup do
    home = tmp_home!("dt-campaigns")

    on_exit(fn -> File.rm_rf(home) end)

    {:ok, home: home}
  end

  describe "graceful empties" do
    test "missing DB file -> empty list / nil" do
      assert Campaigns.list_campaigns() == []
      assert Campaigns.get_campaign("bugsweep-aug") == nil
    end

    test "DB present but campaign tables missing -> empty, never a crash", %{home: home} do
      File.write!(Path.join(home, "judgements.db"), "")
      assert Campaigns.list_campaigns() == []
      assert Campaigns.get_campaign("bugsweep-aug") == nil
    end
  end

  describe "list_campaigns/0" do
    test "returns campaigns with metadata and per-state finding counts", %{home: home} do
      seed_base!(home)

      python!(home, """
      import bin.campaigns as camp
      camp.create_finding(campaign='bugsweep-aug', slug='a-crash', source_kind='sentry')
      camp.create_finding(campaign='bugsweep-aug', slug='b-leak', source_kind='slack')
      camp.set_finding_state('bugsweep-aug', 'b-leak', 'no_go', no_go_reason='already-fixed')
      """)

      assert [bugsweep, release] = Campaigns.list_campaigns()

      assert bugsweep.name == "bugsweep-aug"
      assert bugsweep.kind == "bugsweep"
      assert bugsweep.status == "active"
      assert bugsweep.objective == "crash-class sweep"
      assert bugsweep.time_window == "sentry 7d"
      assert bugsweep.base_commit == "abc123def456"
      assert bugsweep.counts == %{"candidate" => 1, "no_go" => 1}
      assert bugsweep.finding_count == 2

      assert release.name == "release-r1"
      assert release.kind == "release"
      assert release.counts == %{}
      assert release.finding_count == 0
    end
  end

  describe "get_campaign/1" do
    test "unknown name -> nil", %{home: home} do
      seed_base!(home)
      assert Campaigns.get_campaign("nope") == nil
    end

    test "ledger rows carry state, no_go_reason, root cause, summaries", %{home: home} do
      seed_base!(home)

      python!(home, """
      import bin.campaigns as camp
      camp.create_finding(campaign='bugsweep-aug', slug='a-crash', source_kind='sentry',
                          root_cause='NRE on stale handle')
      camp.create_finding(campaign='bugsweep-aug', slug='b-dupe', source_kind='slack')
      camp.set_finding_state('bugsweep-aug', 'b-dupe', 'no_go', no_go_reason='already-fixed')
      """)

      camp = Campaigns.get_campaign("bugsweep-aug")
      assert camp.name == "bugsweep-aug"
      assert camp.base_commit == "abc123def456"

      assert [a, b] = camp.findings
      assert a.slug == "a-crash"
      assert a.source_kind == "sentry"
      assert a.state == "candidate"
      assert a.no_go_reason == nil
      assert a.root_cause == "NRE on stale handle"
      assert a.lens_summary == "—"
      assert a.validation_summary == "—"

      assert b.slug == "b-dupe"
      assert b.state == "no_go"
      assert b.no_go_reason == "already-fixed"
    end
  end
end
