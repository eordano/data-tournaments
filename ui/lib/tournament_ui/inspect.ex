defmodule TournamentUi.Inspect do
  @moduledoc "Read-only adapter for /inspect: stringly-keyed rows per entity; filters — pending: domain_name/status/run, scores: domain_name/rater_type."

  @doc "Counts of rows in each entity, used for the header chips."
  def counts do
    %{
      domains: count("domain"),
      pending: count("pending_judgement"),
      scores: count("score")
    }
  end

  defp count(table) do
    case query("SELECT COUNT(*) FROM #{table}", []) do
      {:ok, [[n]]} -> n
      _ -> 0
    end
  end

  @doc "All active domains."
  def domains do
    sql =
      "SELECT id, name, description, generator_prompt, judge_prompt, " <>
        "rubric, corpus_source, status, created_at " <>
        "FROM domain ORDER BY id"

    case query(sql, []) do
      {:ok, rows} ->
        Enum.map(
          rows,
          &row_to_map(
            [
              :id,
              :name,
              :description,
              :generator_prompt,
              :judge_prompt,
              :rubric,
              :corpus_source,
              :status,
              :created_at
            ],
            &1
          )
        )

      _ ->
        []
    end
  end

  @doc """
  Pending judgements with optional filters.

  Filters: %{domain: name | nil, status: "pending" | "done" | ..., run: tournament_db_path | nil}
  """
  def pending(filters \\ %{}) do
    {where, params} = build_pending_where(filters)

    sql = """
    SELECT pj.id, pj.config_id, pj.tournament_db_path, pj.match_id,
           pj.trace_payload, pj.status, pj.created_at, pj.completed_at,
           pj.domain_id, d.name AS domain_name
    FROM pending_judgement pj
    LEFT JOIN domain d ON d.id = pj.domain_id
    #{where}
    ORDER BY pj.id DESC
    """

    case query(sql, params) do
      {:ok, rows} ->
        cols = [
          :id,
          :config_id,
          :tournament_db_path,
          :match_id,
          :trace_payload,
          :status,
          :created_at,
          :completed_at,
          :domain_id,
          :domain_name
        ]

        Enum.map(rows, &row_to_map(cols, &1))

      _ ->
        []
    end
  end

  defp build_pending_where(filters) do
    clauses = []
    params = []

    {clauses, params} =
      case Map.get(filters, :domain) do
        nil -> {clauses, params}
        "" -> {clauses, params}
        name -> {clauses ++ ["d.name = ?"], params ++ [name]}
      end

    {clauses, params} =
      case Map.get(filters, :status) do
        nil -> {clauses, params}
        "" -> {clauses, params}
        s -> {clauses ++ ["pj.status = ?"], params ++ [s]}
      end

    {clauses, params} =
      case Map.get(filters, :run) do
        nil -> {clauses, params}
        "" -> {clauses, params}
        r -> {clauses ++ ["pj.tournament_db_path = ?"], params ++ [r]}
      end

    where = if clauses == [], do: "", else: "WHERE " <> Enum.join(clauses, " AND ")
    {where, params}
  end

  @doc "Score rows with optional filters."
  def scores(filters \\ %{}) do
    {where, params} = build_score_where(filters)

    sql = """
    SELECT s.id, s.rating_id, s.pending_id, s.template_id, s.rubric_version,
           s.name, s.value, s.rater_type, s.config_id, s.payload,
           s.tournament_db_path, s.match_id, s.created_at,
           d.name AS domain_name
    FROM score s
    LEFT JOIN pending_judgement pj ON pj.id = s.pending_id
    LEFT JOIN domain d ON d.id = pj.domain_id
    #{where}
    ORDER BY s.id DESC
    """

    case query(sql, params) do
      {:ok, rows} ->
        cols = [
          :id,
          :rating_id,
          :pending_id,
          :template_id,
          :rubric_version,
          :name,
          :value,
          :rater_type,
          :config_id,
          :payload,
          :tournament_db_path,
          :match_id,
          :created_at,
          :domain_name
        ]

        Enum.map(rows, &row_to_map(cols, &1))

      _ ->
        []
    end
  end

  defp build_score_where(filters) do
    clauses = []
    params = []

    {clauses, params} =
      case Map.get(filters, :domain) do
        nil -> {clauses, params}
        "" -> {clauses, params}
        name -> {clauses ++ ["d.name = ?"], params ++ [name]}
      end

    {clauses, params} =
      case Map.get(filters, :rater_type) do
        nil -> {clauses, params}
        "" -> {clauses, params}
        r -> {clauses ++ ["s.rater_type = ?"], params ++ [r]}
      end

    where = if clauses == [], do: "", else: "WHERE " <> Enum.join(clauses, " AND ")
    {where, params}
  end

  @doc "Distinct tournament_db_path values for the run-filter dropdown."
  def runs do
    case query(
           "SELECT DISTINCT tournament_db_path FROM pending_judgement ORDER BY tournament_db_path",
           []
         ) do
      {:ok, rows} -> Enum.map(rows, fn [r] -> r end)
      _ -> []
    end
  end

  @doc "Distinct domain names (for filter dropdown)."
  def domain_names do
    case query("SELECT name FROM domain ORDER BY name", []) do
      {:ok, rows} -> Enum.map(rows, fn [r] -> r end)
      _ -> []
    end
  end

  defp row_to_map(cols, values) do
    cols
    |> Enum.zip(values)
    |> Enum.into(%{})
    |> maybe_decode_json()
  end

  defp maybe_decode_json(map) do
    map
    |> decode_field(:trace_payload)
    |> decode_field(:payload)
    |> decode_field(:corpus_source)
  end

  defp decode_field(map, key) do
    case Map.get(map, key) do
      s when is_binary(s) ->
        case Jason.decode(s) do
          {:ok, parsed} -> Map.put(map, key, parsed)
          _ -> map
        end

      _ ->
        map
    end
  end

  defp query(sql, params), do: TournamentUi.Db.query(sql, params, busy_timeout: false)
end
