defmodule TournamentUi.TestSeed do
  @moduledoc "Shared test scaffolding: a throwaway DATA_TOURNAMENTS_HOME and Python-side seeding."

  import ExUnit.Assertions

  @langfuse_stub """
  import bin.prompts as p
  class _S:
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
  p._client_factory = lambda: _S()
  """

  def repo_root, do: File.cwd!() |> Path.join("..") |> Path.expand()

  def tmp_home!(prefix) do
    home = "/tmp/#{prefix}-#{System.os_time(:nanosecond)}-#{System.unique_integer([:positive])}"
    File.mkdir_p!(home)
    System.put_env("DATA_TOURNAMENTS_HOME", home)
    home
  end

  def restore_env(name, nil), do: System.delete_env(name)
  def restore_env(name, value), do: System.put_env(name, value)

  @doc """
  Run `code` under python3 with DATA_TOURNAMENTS_HOME and sys.path (repo root + bin) set;
  `langfuse_stub: true` prepends the offline Langfuse client stub. Asserts exit 0, returns stdout.
  """
  def python!(home, code, opts \\ []) do
    prelude = """
    import os, sys, json, sqlite3
    os.environ['DATA_TOURNAMENTS_HOME'] = '#{home}'
    sys.path.insert(0, '#{repo_root()}')
    sys.path.insert(0, '#{repo_root()}/bin')
    """

    stub = if opts[:langfuse_stub], do: @langfuse_stub, else: ""
    env = [{"DATA_TOURNAMENTS_HOME", home} | Keyword.get(opts, :env, [])]
    cmd_opts = [env: env, stderr_to_stdout: true] ++ Keyword.take(opts, [:cd])
    {out, status} = System.cmd("python3", ["-c", prelude <> stub <> code], cmd_opts)
    assert status == 0, "#{Keyword.get(opts, :label, "seed")} failed: #{out}"
    out
  end

  @doc "Rows of a SELECT against the test home's judgements.db (Exqlite, default connection)."
  def db_query(sql, params \\ []) do
    {:ok, conn} = Exqlite.Sqlite3.open(db_path())
    {:ok, stmt} = Exqlite.Sqlite3.prepare(conn, sql)
    :ok = Exqlite.Sqlite3.bind(stmt, params)
    rows = collect(conn, stmt)
    Exqlite.Sqlite3.release(conn, stmt)
    Exqlite.Sqlite3.close(conn)
    rows
  end

  def db_exec(sql, params) do
    {:ok, conn} = Exqlite.Sqlite3.open(db_path())
    {:ok, stmt} = Exqlite.Sqlite3.prepare(conn, sql)
    :ok = Exqlite.Sqlite3.bind(stmt, params)
    :done = Exqlite.Sqlite3.step(conn, stmt)
    Exqlite.Sqlite3.release(conn, stmt)
    Exqlite.Sqlite3.close(conn)
    :ok
  end

  defp db_path, do: Path.join(System.get_env("DATA_TOURNAMENTS_HOME"), "judgements.db")

  defp collect(conn, stmt) do
    case Exqlite.Sqlite3.step(conn, stmt) do
      {:row, row} -> [row | collect(conn, stmt)]
      :done -> []
    end
  end

  def sql!(home, statements) do
    python!(
      home,
      """
      db = sqlite3.connect('#{home}/judgements.db')
      db.executescript('''#{statements}''')
      db.commit()
      """,
      label: "sql"
    )
  end
end
