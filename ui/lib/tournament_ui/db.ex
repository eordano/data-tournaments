defmodule TournamentUi.Db do
  @moduledoc "Read-only access to `$DATA_TOURNAMENTS_HOME/judgements.db`; `{:error, :no_db}` when it is absent."

  alias Exqlite.Sqlite3

  @busy "PRAGMA busy_timeout = 5000"

  def path, do: Path.join(TournamentUi.Paths.home(), "judgements.db")

  def query(sql, params \\ [], opts \\ []) do
    if File.exists?(path()) do
      {:ok, conn} = Sqlite3.open(path(), mode: :readonly)
      run(conn, sql, params, Keyword.get(opts, :busy_timeout, true))
    else
      {:error, :no_db}
    end
  end

  def ro_query(path, sql, params) do
    {:ok, conn} = Sqlite3.open(path, mode: :readonly)
    run(conn, sql, params, false)
  end

  def run(conn, sql, params, busy_timeout) do
    try do
      if busy_timeout, do: :ok = Sqlite3.execute(conn, @busy)
      {:ok, stmt} = Sqlite3.prepare(conn, sql)
      :ok = Sqlite3.bind(stmt, params)
      rows = collect(conn, stmt, [])
      Sqlite3.release(conn, stmt)
      {:ok, Enum.reverse(rows)}
    catch
      kind, value -> {:error, {kind, value}}
    after
      Sqlite3.close(conn)
    end
  end

  @doc "Decode a query result into maps keyed by `keys`; `json` names columns to decode as :map, :list, :any or :bool."
  def rows(result, keys, json \\ [])
  def rows({:ok, rows}, keys, json), do: Enum.map(rows, &row(&1, keys, json))
  def rows(_, _keys, _json), do: []

  def row(row, keys, json \\ []) do
    map = keys |> Enum.zip(row) |> Map.new()
    Enum.reduce(json, map, fn {key, kind}, acc -> Map.update!(acc, key, &decode(&1, kind)) end)
  end

  def placeholders(list), do: Enum.map_join(list, ", ", fn _ -> "?" end)

  defp decode(raw, :map), do: decode_json(raw, %{}, &is_map/1)
  defp decode(raw, :list), do: decode_json(raw, [], &is_list/1)
  defp decode(raw, :any), do: decode_json(raw, %{}, fn _ -> true end)
  defp decode(value, :bool), do: value in [1, true, "1"]

  defp decode_json(raw, fallback, valid?) when is_binary(raw) do
    case Jason.decode(raw) do
      {:ok, decoded} -> if valid?.(decoded), do: decoded, else: fallback
      _ -> fallback
    end
  end

  defp decode_json(_, fallback, _), do: fallback

  def collect(conn, stmt, acc) do
    case Sqlite3.step(conn, stmt) do
      {:row, row} -> collect(conn, stmt, [row | acc])
      :done -> acc
    end
  end
end
