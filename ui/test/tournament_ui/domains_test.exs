defmodule TournamentUi.DomainsTest do
  use ExUnit.Case, async: false
  import TournamentUi.TestSeed

  alias TournamentUi.Domains

  setup do
    home = tmp_home!("dt-test")

    repo_root = File.cwd!() |> Path.join("..") |> Path.expand()

    seed_script = """
    import os
    os.environ['DATA_TOURNAMENTS_HOME'] = '#{home}'
    import sys
    sys.path.insert(0, '#{repo_root}')
    sys.path.insert(0, '#{repo_root}/bin')
    import bin.prompts as p
    class _Stub:
        class api:
            class prompts:
                @staticmethod
                def list(**kw):
                    M = type('M', (), {'total_pages': 1})
                    return type('R', (), {'data': [], 'meta': M})()
            class prompt_version:
                @staticmethod
                def update(**kw): return None
        def get_prompt(self, name, label='production', version=None):
            raise LookupError(name)
        def create_prompt(self, **kw):
            return type('P', (), {'version': 1, 'prompt': kw['prompt'], 'name': kw['name'], 'labels': kw.get('labels') or []})()
    p._client_factory = lambda: _Stub()
    import judgement; judgement.init_db()
    import bin.domains as d
    d.create_domain(name='alpha', description='Alpha', corpus_source={'kind': 'inline', 'items': []})
    d.create_domain(name='beta',  description='Beta',  corpus_source={'kind': 'inline', 'items': []})
    print('OK')
    """

    {out, status} =
      System.cmd("python3", ["-c", seed_script],
        env: [{"DATA_TOURNAMENTS_HOME", home}],
        stderr_to_stdout: true
      )

    assert status == 0, "seed failed: #{out}"
    assert File.exists?(Path.join(home, "judgements.db"))

    on_exit(fn -> File.rm_rf!(home) end)
    %{home: home}
  end

  test "list/0 returns active domains, newest first" do
    rows = Domains.list()
    assert length(rows) == 2
    names = Enum.map(rows, & &1.name)
    assert "alpha" in names
    assert "beta" in names
  end

  test "get/1 returns a single domain by name" do
    spec = Domains.get("alpha")
    assert spec.name == "alpha"
    assert spec.description == "Alpha"
    assert spec.corpus_source["kind"] == "inline"
  end

  test "get/1 returns nil for unknown domains" do
    assert Domains.get("does-not-exist") == nil
  end

  test "project and goal follow the explicit link, never a matching name", %{home: home} do
    python!(home, """
    import os
    os.environ['DT_OPERATOR'] = 'test-user'
    import bin.campaigns as c
    import bin.catalog as catalog
    c.init()
    catalog.create_project(name='sdk', description='Developer SDK')
    c.create_campaign(project='sdk', name='alpha-similar', kind='bugsweep', objective='Fix lifecycle cleanup')
    c.ensure_campaign_domain('alpha-similar', actor='test-user', sync_prompts=False)
    """)

    assert Domains.get("alpha").project_context == nil
    linked = Enum.find(Domains.list(), & &1.project_context)
    assert linked.project_context.project == "sdk"
    assert linked.project_context.goal == "Fix lifecycle cleanup"
    assert linked.project_context.campaign == "alpha-similar"
  end

  test "domains remain visible when evaluation tables are unavailable", %{home: home} do
    python!(home, """
    import sqlite3, os
    conn = sqlite3.connect(os.path.join(os.environ['DATA_TOURNAMENTS_HOME'], 'judgements.db'))
    conn.execute('DROP TABLE pending_judgement')
    conn.commit()
    """)

    assert length(Domains.list()) == 2
    domain = Domains.get("alpha")
    assert domain.description == "Alpha"
    refute domain.stats_available
  end
end
