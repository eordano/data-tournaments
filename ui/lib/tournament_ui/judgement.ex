defmodule TournamentUi.Judgement do
  @moduledoc """
  Read/write adapter over `${DATA_TOURNAMENTS_HOME}/judgements.db`, mirroring `bin/judgement.py`
  (Python owns the schema: `ensure_initialized/0` shells out to `python3 bin/judgement.py init`
  and degrades to a warning on failure). Rubrics are read from the fabric (`pair_rubrics/0`),
  never listed by hand — a hand-kept list let one page follow a rename while its siblings
  kept querying a dead name.
  """

  alias Exqlite.Sqlite3

  defdelegate repo_root, to: TournamentUi.Paths

  def db_path, do: TournamentUi.Db.path()

  def db_exists?, do: File.exists?(db_path())

  @pair_rubric_sql """
  SELECT DISTINCT name FROM eval_template
  WHERE COALESCE(json_extract(output_definition, '$.judgement_kind'), 'pair') = 'pair'
  ORDER BY name
  """

  @doc "Every pair-shaped rubric (no `judgement_kind` means pair, as in `bin/judgement.py`); the ONLY rubric list in the UI."
  def pair_rubrics do
    case query(@pair_rubric_sql, []) do
      {:ok, rows} -> Enum.map(rows, fn [name] -> name end)
      _ -> []
    end
  end

  @default_rubric_sql """
  SELECT dflt_value FROM pragma_table_info('domain') WHERE name = 'rubric'
  """

  @doc "The `domain.rubric` schema DEFAULT (never named here); nil when the fabric is not initialized."
  def default_rubric do
    case query(@default_rubric_sql, []) do
      {:ok, [[value] | _]} when is_binary(value) -> String.trim(value, "'")
      _ -> nil
    end
  end

  @discarded_side %{"discard-a" => :a, "discard-b" => :b}

  @doc "Verdicts that permanently eject ONE side (mirrors `bin/swiss.py` `EJECTED_SIDE_BY_VERDICT`); the other side is untouched."
  def discard_verdicts, do: Map.keys(@discarded_side) |> Enum.sort()

  def discard_verdict?(verdict), do: Map.has_key?(@discarded_side, verdict)

  @doc "`:a`, `:b`, or nil — which side of the pairing this verdict ejects."
  def discarded_side(verdict), do: Map.get(@discarded_side, verdict)

  defp initialized? do
    db_exists?() and table_exists?("pending_judgement") and table_exists?("domain")
  end

  @doc """
  Bootstrap the schema via `python3 bin/judgement.py init` unless every core table exists
  (a partial DB must not count). `{:error, reason}` on failure, never raises.
  `JUDGEMENT_CLI_CMD` overrides the command (whitespace-split, `init` appended).
  """
  def ensure_initialized do
    if initialized?(), do: :ok, else: run_init_cli()
  end

  defp run_init_cli do
    {cmd, args} = init_cli()

    case System.cmd(cmd, args, cd: repo_root(), stderr_to_stdout: true) do
      {_out, 0} ->
        :ok

      {out, status} ->
        {:error, "judgement init exited #{status}: #{String.slice(String.trim(out), 0, 300)}"}
    end
  rescue
    e -> {:error, Exception.message(e)}
  end

  defp init_cli do
    case System.get_env("JUDGEMENT_CLI_CMD") do
      nil ->
        {"python3", [Path.join(repo_root(), "bin/judgement.py"), "init"]}

      override ->
        [cmd | args] = String.split(override)
        {cmd, args ++ ["init"]}
    end
  end

  defp table_exists?(name) do
    case query("SELECT name FROM sqlite_master WHERE type='table' AND name = ?", [name]) do
      {:ok, [_ | _]} -> true
      _ -> false
    end
  end

  @pending_select """
  SELECT p.id, p.tournament_db_path, p.match_id, p.trace_id,
         p.trace_payload, p.created_at,
         c.rater_type,
         t.name AS template_name, t.version AS template_version,
         t.output_definition,
         d.name AS domain_name,
         d.description AS domain_description,
         d.judge_prompt AS judge_prompt_name
  """

  @pending_from """
  FROM pending_judgement p
  JOIN job_configuration c ON c.id = p.config_id
  JOIN eval_template t ON t.id = c.template_id
  LEFT JOIN domain d ON d.id = p.domain_id
  """

  @doc "Pending rows for `rater_type` (default `\"human\"`) as decoded maps (`trace_payload`/`output_definition` parsed)."
  def list_pending(opts \\ []) do
    rater_type = Keyword.get(opts, :rater_type, "human")
    limit = Keyword.get(opts, :limit, 50)
    {domain_where, domain_params} = domain_filter_sql(Keyword.get(opts, :domain))

    sql = """
    #{@pending_select}
    #{@pending_from}
    WHERE p.status = 'pending' AND c.rater_type = ? #{domain_where}
    ORDER BY p.created_at ASC
    LIMIT ?
    """

    case query(sql, [rater_type] ++ domain_params ++ [limit]) do
      {:ok, rows} -> Enum.map(rows, &decode_pending/1)
      {:error, _} -> []
    end
  end

  defp decode_pending([
         id,
         tdb_path,
         match_id,
         trace_id,
         trace_payload,
         created_at,
         rater_type,
         template_name,
         template_version,
         output_definition,
         domain_name,
         domain_description,
         judge_prompt_name
       ]) do
    %{
      id: id,
      tournament_db_path: tdb_path,
      match_id: match_id,
      trace_id: trace_id,
      trace_payload: parse_json(trace_payload),
      created_at: created_at,
      rater_type: rater_type,
      template_name: template_name,
      template_version: template_version,
      output_definition: parse_json(output_definition),
      domain_name: domain_name,
      domain_description: domain_description,
      judge_prompt_name: judge_prompt_name
    }
  end

  @doc "Swiss round of a payload: integer `round`, else parsed from the `\"R<round>-<slot>\"` label, else nil (roundless, never withheld)."
  def payload_round(payload) when is_map(payload) do
    case Map.get(payload, "round") do
      n when is_integer(n) -> n
      n when is_binary(n) -> parse_round_int(n)
      _ -> label_round(Map.get(payload, "label"))
    end
  end

  def payload_round(_), do: nil

  defp label_round("R" <> rest) when is_binary(rest) do
    rest |> String.split("-") |> List.first() |> parse_round_int()
  end

  defp label_round(_), do: nil

  defp parse_round_int(value) when is_binary(value) do
    case Integer.parse(value) do
      {n, ""} -> n
      _ -> nil
    end
  end

  defp parse_round_int(_), do: nil

  @doc """
  `%{rows: pending rows, rounds: %{pool_path => %{round, remaining, total}}}` — only each
  pool's lowest open round is offered (round N+1 pairings derive from round N standings);
  roundless payloads are always offered. Options as `list_pending/1`.
  """
  def open_round_queue(opts \\ []) do
    rows = list_pending(opts)

    open =
      Enum.reduce(rows, %{}, fn row, acc ->
        case payload_round(row.trace_payload) do
          nil -> acc
          n -> Map.update(acc, row.tournament_db_path, n, &min(&1, n))
        end
      end)

    offered =
      Enum.filter(rows, fn row ->
        case payload_round(row.trace_payload) do
          nil -> true
          n -> n == Map.get(open, row.tournament_db_path)
        end
      end)

    %{
      rows: offered,
      rounds:
        round_progress(open, Keyword.get(opts, :rater_type, "human"), Keyword.get(opts, :domain))
    }
  end

  defp round_progress(open, _rater_type, _domain) when map_size(open) == 0, do: %{}

  defp round_progress(open, rater_type, domain) do
    {domain_where, domain_params} = domain_filter_sql(domain)

    sql = """
    SELECT p.tournament_db_path,
           json_extract(p.trace_payload, '$.round'),
           json_extract(p.trace_payload, '$.label'),
           p.status
    FROM pending_judgement p
    JOIN job_configuration c ON c.id = p.config_id
    LEFT JOIN domain d ON d.id = p.domain_id
    WHERE c.rater_type = ? #{domain_where}
    """

    case query(sql, [rater_type] ++ domain_params) do
      {:ok, rows} -> tally_rounds(rows, open)
      {:error, _} -> %{}
    end
  end

  defp tally_rounds(rows, open) do
    Enum.reduce(rows, %{}, fn [path, round, label, status], acc ->
      round = payload_round(%{"round" => round, "label" => label})
      target = Map.get(open, path)

      if round != nil and round == target do
        Map.update(
          acc,
          path,
          %{round: round, remaining: pending_unit(status), total: 1},
          fn tally ->
            %{
              tally
              | remaining: tally.remaining + pending_unit(status),
                total: tally.total + 1
            }
          end
        )
      else
        acc
      end
    end)
  end

  defp pending_unit("pending"), do: 1
  defp pending_unit(_), do: 0

  @doc "Judgement row by id regardless of status (permalinks outlive judging): decoded map plus `:status`, or nil."
  def get_judgement(id) when is_integer(id) do
    sql = """
    #{@pending_select},
           p.status
    #{@pending_from}
    WHERE p.id = ?
    """

    case query(sql, [id]) do
      {:ok, [row | _]} ->
        {status, core} = List.pop_at(row, -1)
        Map.put(decode_pending(core), :status, status)

      _ ->
        nil
    end
  end

  def get_judgement(_), do: nil

  @doc "Attribution (not authentication) for writes: `DT_OPERATOR`, falling back to \"anon\"."
  def operator_identity, do: System.get_env("DT_OPERATOR") || "anon"

  @doc "Fail-closed `DT_OPERATOR` with no fallback, so an unset identity disables gated controls."
  def operator, do: System.get_env("DT_OPERATOR")

  @doc "Write verdict + confidence Score rows and mark the pending row done; `{:ok, rating_id}` or `{:error, reason}`."
  def submit_human(pending_id, verdict, confidence, opts \\ [])
      when is_integer(pending_id) and is_binary(verdict) and is_binary(confidence) do
    rationale = Keyword.get(opts, :rationale)
    rater_id = Keyword.get(opts, :rater_id) || operator_identity()
    identity_source = Keyword.get(opts, :identity_source) || "legacy:DT_OPERATOR"

    with :ok <- validate_required_text(rater_id, "rater_id"),
         :ok <- validate_required_text(identity_source, "identity_source"),
         {:ok, pending} <- fetch_pending_with_status(pending_id, "pending"),
         :ok <- validate_entry(pending.output_definition, verdict, confidence, rationale, "") do
      rating_id = uuid()
      rater = human_rater(rater_id, identity_source)

      verdict_meta =
        Map.merge(%{"rater" => rater}, if(rationale, do: %{"rationale" => rationale}, else: %{}))

      now = now_str()

      finish_judgement(pending, rating_id, now, [
        score_insert(pending, rating_id, "judgement.verdict", verdict, verdict_meta, now),
        score_insert(
          pending,
          rating_id,
          "judgement.confidence",
          confidence,
          %{"rater" => rater},
          now
        )
      ])
    end
  end

  @doc """
  Multi-subject submit (docs/design/judgement-wheel-v2.md §3): `subjects` maps name =>
  %{"verdict", "confidence", "rationale"}; each writes `judgement.<subject>.verdict` /
  `.confidence` Score rows under ONE rating_id and the pending row resolves once.
  """
  def submit_human_subjects(pending_id, subjects, opts \\ [])
      when is_integer(pending_id) and is_map(subjects) do
    rater_id = Keyword.get(opts, :rater_id) || operator_identity()
    identity_source = Keyword.get(opts, :identity_source) || "legacy:DT_OPERATOR"
    subject_order = Keyword.get(opts, :subject_order, Enum.sort(Map.keys(subjects)))

    with :ok <- validate_required_text(rater_id, "rater_id"),
         :ok <- validate_required_text(identity_source, "identity_source"),
         {:ok, pending} <- fetch_pending_with_status(pending_id, "pending"),
         :ok <- validate_subject_entries(subjects, subject_order, pending.output_definition) do
      rating_id = uuid()
      rater = human_rater(rater_id, identity_source)
      now = now_str()

      score_ops =
        Enum.flat_map(subject_order, fn subject ->
          entry = Map.fetch!(subjects, subject)
          rationale = entry["rationale"]

          verdict_meta =
            Map.merge(
              %{"rater" => rater, "subject" => subject},
              if(is_binary(rationale) and rationale != "",
                do: %{"rationale" => rationale},
                else: %{}
              )
            )

          [
            score_insert(
              pending,
              rating_id,
              "judgement.#{subject}.verdict",
              entry["verdict"],
              verdict_meta,
              now
            ),
            score_insert(
              pending,
              rating_id,
              "judgement.#{subject}.confidence",
              entry["confidence"],
              %{"rater" => rater, "subject" => subject},
              now
            )
          ]
        end)

      finish_judgement(pending, rating_id, now, score_ops)
    end
  end

  defp finish_judgement(pending, rating_id, now, score_ops) do
    done =
      {"UPDATE pending_judgement SET status='done', rating_id=?, completed_at=? WHERE id=?",
       [rating_id, now, pending.id]}

    with :ok <- write_transaction(score_ops ++ [done]), do: {:ok, rating_id}
  end

  defp score_insert(pending, rating_id, name, value, metadata, now) do
    {"INSERT INTO score(rating_id, pending_id, template_id, rubric_version, name, data_type, value, metadata, tournament_db_path, match_id, trace_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
     [
       rating_id,
       pending.id,
       pending.template_id,
       pending.template_version,
       name,
       "CATEGORICAL",
       value,
       Jason.encode!(metadata),
       pending.tournament_db_path,
       pending.match_id,
       pending.trace_id,
       now
     ]}
  end

  defp validate_subject_entries(subjects, subject_order, outdef) do
    Enum.reduce_while(subject_order, :ok, fn subject, :ok ->
      case Map.get(subjects, subject) do
        %{"verdict" => v, "confidence" => c} = entry ->
          case validate_entry(outdef, v, c, entry["rationale"], "#{subject} ") do
            :ok -> {:cont, :ok}
            error -> {:halt, error}
          end

        _ ->
          {:halt, {:error, "missing verdict/confidence for subject #{inspect(subject)}"}}
      end
    end)
  end

  defp validate_entry(outdef, verdict, confidence, rationale, prefix) do
    with :ok <- validate_enum(verdict, outdef["verdict_enum"], prefix <> "verdict"),
         :ok <-
           validate_enum(
             confidence,
             outdef["confidence_enum"] || ["low", "mid", "high"],
             prefix <> "confidence"
           ) do
      validate_rationale(rationale, outdef["rationale_required"])
    end
  end

  defp fetch_pending_with_status(pending_id, want) do
    sql = """
    SELECT p.id, p.tournament_db_path, p.match_id, p.trace_id, p.status,
           c.template_id,
           t.version AS template_version,
           t.output_definition
    FROM pending_judgement p
    JOIN job_configuration c ON c.id = p.config_id
    JOIN eval_template t ON t.id = c.template_id
    WHERE p.id = ?
    """

    case query(sql, [pending_id]) do
      {:ok, [[id, tdb_path, match_id, trace_id, ^want, template_id, template_version, outdef]]} ->
        {:ok,
         %{
           id: id,
           tournament_db_path: tdb_path,
           match_id: match_id,
           trace_id: trace_id,
           template_id: template_id,
           template_version: template_version,
           output_definition: parse_json(outdef)
         }}

      {:ok, [[_id, _, _, _, status, _, _, _]]} when want == "pending" ->
        {:error, "pending row already #{status}"}

      {:ok, [[_id, _, _, _, status, _, _, _]]} ->
        {:error,
         "pending row is '#{status}', not 'done' — only completed judgements can be revised"}

      {:ok, []} ->
        {:error, "pending row not found"}

      {:error, e} ->
        {:error, "query failed: #{inspect(e)}"}
    end
  end

  defp validate_enum(value, enum, field) when is_list(enum) do
    if value in enum,
      do: :ok,
      else: {:error, "#{field} #{inspect(value)} not in #{inspect(enum)}"}
  end

  defp validate_enum(_, _, field), do: {:error, "no enum for #{field}"}

  defp validate_rationale(_rationale, false), do: :ok
  defp validate_rationale(_rationale, nil), do: :ok

  defp validate_rationale(rationale, true) do
    if is_binary(rationale) and String.trim(rationale) != "",
      do: :ok,
      else: {:error, "rubric requires rationale"}
  end

  @doc """
  Revise a 'done' judgement: new Score rows plus one `judgement_revision` row; old rows and
  the pending status are untouched. Refuses when the row is not 'done', `previous_rating_id`
  is not the chain tip, or `reason` is empty; runs under BEGIN IMMEDIATE so the staleness check
  and inserts are atomic. `{:ok, new_rating_id}` or `{:error, reason}`.
  """
  def revise_human(pending_id, previous_rating_id, verdict, confidence, opts \\ [])
      when is_integer(pending_id) and is_binary(previous_rating_id) and
             is_binary(verdict) and is_binary(confidence) do
    reason = Keyword.get(opts, :reason)
    rationale = Keyword.get(opts, :rationale)
    revised_by = Keyword.get(opts, :revised_by) || operator_identity()
    identity_source = Keyword.get(opts, :identity_source) || "legacy:DT_OPERATOR"

    with :ok <- validate_required_text(reason, "revision reason"),
         :ok <- validate_required_text(revised_by, "revised_by"),
         :ok <- validate_required_text(identity_source, "identity_source"),
         {:ok, pending} <- fetch_pending_with_status(pending_id, "done"),
         :ok <- validate_entry(pending.output_definition, verdict, confidence, rationale, "") do
      rating_id = uuid()
      rater = human_rater(revised_by, identity_source)

      verdict_meta =
        Map.merge(
          %{"rater" => rater},
          if(is_binary(rationale) and rationale != "",
            do: %{"rationale" => rationale},
            else: %{}
          )
        )

      now = now_str()

      score_ops = [
        score_insert(pending, rating_id, "judgement.verdict", verdict, verdict_meta, now),
        score_insert(
          pending,
          rating_id,
          "judgement.confidence",
          confidence,
          %{"rater" => rater},
          now
        )
      ]

      revise_transaction(pending_id, previous_rating_id, rating_id, score_ops, %{
        revised_by: String.trim(revised_by),
        reason: String.trim(reason)
      })
    end
  end

  defp revise_transaction(pending_id, previous_rating_id, rating_id, score_ops, rev) do
    {:ok, conn} = Sqlite3.open(db_path(), mode: :readwrite)

    try do
      :ok = Sqlite3.execute(conn, "BEGIN IMMEDIATE")

      case conn_effective_rating(conn, pending_id) do
        ^previous_rating_id ->
          Enum.each(score_ops, &exec(conn, &1))

          exec(
            conn,
            {"INSERT INTO judgement_revision(pending_id, previous_rating_id, new_rating_id, revised_by, reason) VALUES (?,?,?,?,?)",
             [pending_id, previous_rating_id, rating_id, rev.revised_by, rev.reason]}
          )

          :ok = Sqlite3.execute(conn, "COMMIT")
          {:ok, rating_id}

        other ->
          Sqlite3.execute(conn, "ROLLBACK")

          {:error,
           "stale revision: previous rating #{previous_rating_id} is not the effective rating #{inspect(other)} — someone revised first; reload and retry"}
      end
    catch
      kind, value ->
        Sqlite3.execute(conn, "ROLLBACK")
        {:error, {kind, value}}
    after
      Sqlite3.close(conn)
    end
  end

  defp conn_effective_rating(conn, pending_id) do
    sql = """
    SELECT COALESCE(
      (SELECT new_rating_id FROM judgement_revision
         WHERE pending_id = ?1 ORDER BY id DESC LIMIT 1),
      (SELECT rating_id FROM pending_judgement WHERE id = ?1))
    """

    {:ok, stmt} = Sqlite3.prepare(conn, sql)
    :ok = Sqlite3.bind(stmt, [pending_id])

    result =
      case Sqlite3.step(conn, stmt) do
        {:row, [value]} -> value
        _ -> nil
      end

    Sqlite3.release(conn, stmt)
    result
  end

  defp validate_required_text(value, field) do
    if is_binary(value) and String.trim(value) != "",
      do: :ok,
      else: {:error, "#{field} must be non-empty"}
  end

  defp human_rater(rater_id, identity_source) do
    %{
      "type" => "human",
      "userId" => String.trim(rater_id),
      "identitySource" => String.trim(identity_source)
    }
  end

  @doc "Revision chain, original first (`revised_by: nil, reason: nil`), tip last: `[%{rating_id, revised_by, reason, created_at}]`."
  def revision_chain(pending_id) when is_integer(pending_id) do
    Map.get(revisions_by_pending([pending_id]), pending_id, [])
  end

  defp revisions_by_pending([]), do: %{}

  defp revisions_by_pending(pending_ids) do
    ids = Enum.uniq(pending_ids)
    placeholders = TournamentUi.Db.placeholders(ids)

    base_sql = """
    SELECT id, rating_id, completed_at FROM pending_judgement
    WHERE id IN (#{placeholders}) AND rating_id IS NOT NULL
    """

    rev_sql = """
    SELECT pending_id, new_rating_id, revised_by, reason, created_at
    FROM judgement_revision
    WHERE pending_id IN (#{placeholders})
    ORDER BY id ASC
    """

    with {:ok, base_rows} <- query(base_sql, ids),
         {:ok, rev_rows} <- query(rev_sql, ids) do
      revs =
        Enum.group_by(rev_rows, &List.first/1, fn [_pid, rid, by, reason, at] ->
          %{rating_id: rid, revised_by: by, reason: reason, created_at: at}
        end)

      Map.new(base_rows, fn [pid, rid, completed_at] ->
        original = %{rating_id: rid, revised_by: nil, reason: nil, created_at: completed_at}
        {pid, [original | Map.get(revs, pid, [])]}
      end)
    else
      _ -> %{}
    end
  end

  @doc "One map per judgement (verdict joined with confidence); scope defaults to `pair_rubrics/0`, narrowed by `:rubric`/`:rubrics`, `:rater_type`, `:domain`."
  def list_judgements(opts \\ []) do
    rubrics = rubric_scope(opts)
    rater_type = Keyword.get(opts, :rater_type)
    limit = Keyword.get(opts, :limit, 200)

    {rater_where, rater_params} =
      if is_binary(rater_type) and rater_type != "",
        do: {" AND json_extract(s_v.metadata, '$.rater.type') = ?", [rater_type]},
        else: {"", []}

    {domain_where, domain_params} = domain_filter_sql(Keyword.get(opts, :domain))

    rubric_placeholders = Enum.map_join(rubrics, ",", fn _ -> "?" end)

    sql = """
    SELECT s_v.rating_id, s_v.value AS verdict, s_v.metadata AS verdict_meta,
           s_c.value AS confidence, s_c.metadata AS confidence_meta,
           s_v.tournament_db_path, s_v.match_id, s_v.trace_id,
           s_v.rubric_version, t.name AS rubric, s_v.created_at,
           p.id AS pending_id, p.trace_payload, d.id AS domain_id, d.name AS domain_name,
           p.status AS pending_status
    FROM score s_v
    JOIN score s_c ON s_c.rating_id = s_v.rating_id AND s_c.name = 'judgement.confidence'
    JOIN eval_template t ON t.id = s_v.template_id
    LEFT JOIN pending_judgement p ON p.id = s_v.pending_id
    LEFT JOIN domain d ON d.id = p.domain_id
    WHERE s_v.name = 'judgement.verdict' AND t.name IN (#{rubric_placeholders})
      #{rater_where} #{domain_where}
    ORDER BY s_v.created_at DESC
    LIMIT ?
    """

    if rubrics == [] do
      []
    else
      case query(sql, rubrics ++ rater_params ++ domain_params ++ [limit]) do
        {:ok, rows} -> rows |> Enum.map(&decode_judgement/1) |> annotate_revisions()
        {:error, _} -> []
      end
    end
  end

  defp rubric_scope(opts) do
    cond do
      is_list(opts[:rubrics]) -> opts[:rubrics]
      is_binary(opts[:rubric]) -> [opts[:rubric]]
      true -> pair_rubrics()
    end
  end

  defp annotate_revisions(rows) do
    chains =
      rows
      |> Enum.map(& &1.pending_id)
      |> Enum.filter(&is_integer/1)
      |> revisions_by_pending()

    Enum.map(rows, fn row ->
      chain = Map.get(chains, row.pending_id, [])

      if length(chain) < 2 do
        Map.merge(row, %{
          superseded: false,
          revised: false,
          revision_chain: [],
          revision_reason: nil,
          revised_by: nil
        })
      else
        tip = List.last(chain)
        own = Enum.find(chain, &(&1.rating_id == row.rating_id))

        Map.merge(row, %{
          superseded: row.rating_id != tip.rating_id,
          revised: row.rating_id == tip.rating_id,
          revision_chain: chain,
          revision_reason: own && own.reason,
          revised_by: own && own.revised_by
        })
      end
    end)
  end

  defp decode_judgement([
         rating_id,
         verdict,
         verdict_meta,
         confidence,
         _confidence_meta,
         tdb_path,
         match_id,
         trace_id,
         rubric_version,
         rubric,
         created_at,
         pending_id,
         trace_payload,
         domain_id,
         domain_name,
         pending_status
       ]) do
    vmeta = parse_json(verdict_meta)
    payload = parse_json(trace_payload)
    fallback_name = Path.basename(tdb_path, ".db")

    %{
      rating_id: rating_id,
      rubric: rubric,
      rubric_version: rubric_version,
      verdict: verdict,
      confidence: confidence,
      rationale: Map.get(vmeta, "rationale"),
      rater: Map.get(vmeta, "rater") || %{},
      tournament_db_path: tdb_path,
      tournament_name: domain_name || fallback_name,
      domain_id: domain_id,
      domain_name: domain_name,
      pending_id: pending_id,
      pending_status: pending_status,
      match_id: match_id,
      trace_id: trace_id,
      trace_payload: payload,
      match_label: Map.get(payload, "label") || "Match #{match_id}",
      card_a: decode_card(payload, "card_a", "input_a", "Candidate A"),
      card_b: decode_card(payload, "card_b", "input_b", "Candidate B"),
      created_at: created_at
    }
  end

  @doc """
  Card identity = sha256 of body, else text, else title (the `_side_snapshot` rule in
  `bin/judgement.py`), never `source_ref`, which `bin/generate_cards.py` shares across cards.
  Ref-only payloads key on the ref string here (UI-local; `bin/standings_view.py` keys its own).
  """
  def item_key(card) do
    :crypto.hash(:sha256, snapshot_text(card))
    |> Base.encode16(case: :lower)
    |> binary_part(0, 16)
  end

  defp snapshot_text(card) do
    [Map.get(card, :body), Map.get(card, :text), Map.get(card, :title)]
    |> Enum.find("", fn value -> is_binary(value) and value != "" end)
  end

  defp export_side(payload, card_key, input_key) do
    case Map.get(payload, card_key) do
      card when is_map(card) ->
        %{
          title: card["title"],
          body: card["body"] || card["text"],
          source_ref: card["source_ref"] || card["ref"]
        }

      _ ->
        Map.get(payload, input_key)
    end
  end

  defp decode_card(payload, card_key, input_key, fallback_title) do
    case Map.get(payload, card_key) do
      card when is_map(card) ->
        %{
          title: card["title"] || fallback_title,
          body: card["body"] || card["text"] || "",
          source_ref: card["source_ref"] || card["ref"]
        }

      _ ->
        value = Map.get(payload, input_key)

        %{
          title: source_title(value, fallback_title),
          body: if(is_binary(value), do: value, else: ""),
          source_ref: if(is_binary(value), do: value, else: nil)
        }
    end
  end

  defp source_title(value, fallback) when is_binary(value) do
    case Path.basename(value) do
      "" -> fallback
      title -> title
    end
  end

  defp source_title(_, fallback), do: fallback

  def counts(opts \\ []) do
    domain = Keyword.get(opts, :domain)

    if not db_exists?() do
      %{pending_human: 0, pending_llm: 0, judgements_total: 0, db_present: false}
    else
      %{
        pending_human: count_pending("human", domain),
        pending_llm: count_pending("llm", domain),
        judgements_total: count_scores(domain),
        db_present: true
      }
    end
  end

  defp count_pending(rater_type, domain) do
    {domain_where, domain_params} = domain_filter_sql(domain)

    sql = """
    SELECT COUNT(*) FROM pending_judgement p
    JOIN job_configuration c ON c.id = p.config_id
    LEFT JOIN domain d ON d.id = p.domain_id
    WHERE p.status='pending' AND c.rater_type = ? #{domain_where}
    """

    case query(sql, [rater_type] ++ domain_params) do
      {:ok, [[n]]} -> n || 0
      _ -> 0
    end
  end

  defp count_scores(domain) do
    {domain_where, domain_params} = domain_filter_sql(domain)

    sql = """
    SELECT COUNT(*) FROM score s
    LEFT JOIN pending_judgement p ON p.id = s.pending_id
    LEFT JOIN domain d ON d.id = p.domain_id
    WHERE s.name='judgement.verdict' #{domain_where}
    """

    case query(sql, domain_params) do
      {:ok, [[n]]} -> n || 0
      _ -> 0
    end
  end

  defp domain_filter_sql(domain) when is_binary(domain) and domain != "",
    do: {" AND d.name = ?", [domain]}

  defp domain_filter_sql(_domain), do: {"", []}

  @doc "JSONL export records; same rubric scope as `list_judgements/1` so the export never covers less than the page."
  def export_records(opts \\ []) do
    list_judgements(
      rubrics: rubric_scope(opts),
      rater_type: Keyword.get(opts, :rater_type),
      domain: Keyword.get(opts, :domain),
      limit: 10_000
    )
    |> Enum.map(fn j ->
      payload =
        if map_size(j.trace_payload) > 0,
          do: j.trace_payload,
          else: read_trace_payload(j.tournament_db_path, j.match_id) || %{}

      %{
        ratingId: j.rating_id,
        rubric: j.rubric,
        rubricVersion: j.rubric_version,
        trace: %{
          tournamentDbPath: j.tournament_db_path,
          tournamentName: j.tournament_name,
          domainName: j.domain_name,
          matchId: j.match_id,
          label: Map.get(payload, "label"),
          input_a: export_side(payload, "card_a", "input_a"),
          input_b: export_side(payload, "card_b", "input_b"),
          synthesis: Map.get(payload, "synthesis") || Map.get(payload, "conclusion"),
          winner_id: Map.get(payload, "winner_id"),
          winner_reasoning: Map.get(payload, "winner_reasoning"),
          langfuseTraceId: j.trace_id
        },
        judgement: %{
          verdict: j.verdict,
          confidence: j.confidence,
          rationale: j.rationale
        },
        rater: j.rater,
        createdAt: j.created_at
      }
    end)
  end

  @match_cols "id, round, slot, input_a, input_b, is_bye, conclusion"

  defp read_trace_payload(tdb_path, match_id) do
    if not File.exists?(tdb_path) do
      nil
    else
      sql_new =
        "SELECT #{@match_cols}, synthesis, winner_id, winner_reasoning, trace_id FROM matches WHERE id = ?"

      sql_old = "SELECT #{@match_cols} FROM matches WHERE id = ?"

      case TournamentUi.Db.ro_query(tdb_path, sql_new, [match_id]) do
        {:ok, [row]} ->
          trace_payload(row)

        _ ->
          case TournamentUi.Db.ro_query(tdb_path, sql_old, [match_id]) do
            {:ok, [row]} -> trace_payload(row)
            _ -> nil
          end
      end
    end
  end

  defp trace_payload([id, round, slot, a, b, is_bye, conclusion | rest]) do
    base = %{
      "match_id" => id,
      "label" => "R#{round}-#{slot + 1}",
      "round" => round,
      "slot" => slot,
      "input_a" => a,
      "input_b" => b,
      "is_bye" => is_bye == 1,
      "conclusion" => conclusion
    }

    case rest do
      [synthesis, winner_id, winner_reasoning, trace_id] ->
        Map.merge(base, %{
          "synthesis" => synthesis,
          "winner_id" => winner_id,
          "winner_reasoning" => winner_reasoning,
          "trace_id" => trace_id
        })

      [] ->
        base
    end
  end

  @doc "One read-only SELECT against the fabric DB; `{:error, :no_db}` instead of raising when it is absent."
  def fabric_query(sql, params), do: query(sql, params)

  defp query(sql, params), do: TournamentUi.Db.query(sql, params, busy_timeout: false)

  defp exec(conn, {sql, params}) do
    {:ok, stmt} = Sqlite3.prepare(conn, sql)
    :ok = Sqlite3.bind(stmt, params)
    :done = Sqlite3.step(conn, stmt)
    Sqlite3.release(conn, stmt)
  end

  defp write_transaction(ops) do
    {:ok, conn} = Sqlite3.open(db_path(), mode: :readwrite)

    try do
      :ok = Sqlite3.execute(conn, "BEGIN")
      Enum.each(ops, &exec(conn, &1))
      :ok = Sqlite3.execute(conn, "COMMIT")
      :ok
    catch
      kind, value ->
        Sqlite3.execute(conn, "ROLLBACK")
        {:error, {kind, value}}
    after
      Sqlite3.close(conn)
    end
  end

  defp parse_json(nil), do: %{}

  defp parse_json(s) when is_binary(s) do
    case Jason.decode(s) do
      {:ok, m} -> m
      _ -> %{}
    end
  end

  defp uuid, do: :crypto.strong_rand_bytes(16) |> Base.encode16(case: :lower)

  defp now_str, do: DateTime.to_iso8601(DateTime.utc_now())
end
