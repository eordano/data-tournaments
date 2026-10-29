defmodule TournamentUi.Environment do
  @moduledoc """
  Read-only adapter for rubrics (`eval_template`), pipelines (`pipeline` + `domain_pipeline`) and
  policies (`policy`). Readers return `{:ok, []}` for an empty table and `:unavailable` for a
  missing DB or table. SECURITY: `list_policies/0` returns names, kind, scope and approver NAMES
  only; rule bodies are dropped so secret values never reach a template.
  """

  @doc "All eval_template versions (name, version DESC) with wheel-v2 fields and legacy defaults (kind `pair`, subjects `[\"execution\"]`)."
  def list_rubrics do
    sql = """
    SELECT name, version, output_definition, created_at
    FROM eval_template ORDER BY name ASC, version DESC
    """

    case query(sql, []) do
      {:ok, rows} ->
        {:ok,
         Enum.map(rows, fn [name, version, outdef_json, created_at] ->
           outdef = parse_json(outdef_json)

           %{
             name: name,
             version: version,
             judgement_kind: outdef["judgement_kind"] || "pair",
             subjects: normalize_subjects(outdef["subjects"]),
             wheel?: is_map(outdef["wheel"]) and map_size(outdef["wheel"]) > 0,
             verdict_enum: normalize_enum(outdef["verdict_enum"]),
             created_at: created_at
           }
         end)}

      _ ->
        :unavailable
    end
  end

  defp normalize_subjects(subjects) when is_list(subjects), do: subjects
  defp normalize_subjects(_), do: ["execution"]

  defp normalize_enum(values) when is_list(values), do: Enum.filter(values, &is_binary/1)
  defp normalize_enum(_), do: []

  @doc """
  All pipeline versions ordered by (name, version), each with its parsed
  stage list (maps with "key" plus either judgement fields or "action")
  and the definition digest.
  """
  def list_pipelines do
    sql = """
    SELECT name, version, definition, definition_digest, created_at
    FROM pipeline ORDER BY name ASC, version ASC
    """

    case query(sql, []) do
      {:ok, rows} ->
        {:ok,
         Enum.map(rows, fn [name, version, definition_json, digest, created_at] ->
           definition = parse_json(definition_json)

           %{
             name: name,
             version: version,
             digest: digest,
             stages: stages_of(definition),
             created_at: created_at
           }
         end)}

      _ ->
        :unavailable
    end
  end

  defp stages_of(%{"stages" => stages}) when is_list(stages),
    do: Enum.filter(stages, &is_map/1)

  defp stages_of(_), do: []

  @doc "Domain → pipeline bindings, ordered by domain name."
  def list_bindings do
    sql = """
    SELECT d.name, p.name, p.version, dp.created_at
    FROM domain_pipeline dp
    JOIN domain d ON d.id = dp.domain_id
    JOIN pipeline p ON p.id = dp.pipeline_id
    ORDER BY d.name ASC
    """

    case query(sql, []) do
      {:ok, rows} ->
        {:ok,
         Enum.map(rows, fn [domain, pipeline, version, created_at] ->
           %{domain: domain, pipeline: pipeline, version: version, created_at: created_at}
         end)}

      _ ->
        :unavailable
    end
  end

  @doc """
  Pipeline bindings for the given domain names, each with the bound
  pipeline's stage count. Empty list when none (or when tables are missing
  — a campaign hub section, so absence renders as an honest empty).
  """
  def bindings_for_domains([]), do: []

  def bindings_for_domains(domain_names) when is_list(domain_names) do
    sql = """
    SELECT d.name, p.name, p.version, p.definition
    FROM domain_pipeline dp
    JOIN domain d ON d.id = dp.domain_id
    JOIN pipeline p ON p.id = dp.pipeline_id
    WHERE d.name IN (#{TournamentUi.Db.placeholders(domain_names)})
    ORDER BY d.name ASC
    """

    case query(sql, domain_names) do
      {:ok, rows} ->
        Enum.map(rows, fn [domain, pipeline, version, definition_json] ->
          %{
            domain: domain,
            pipeline: pipeline,
            version: version,
            stage_count: definition_json |> parse_json() |> stages_of() |> length()
          }
        end)

      _ ->
        []
    end
  end

  @doc """
  Policy rows: name, kind, status, plus scope and approver NAMES parsed
  out of the rule JSON. The rule body itself is never returned (no secret
  values, no rule dumps).
  """
  def list_policies do
    sql = "SELECT name, kind, rule, status, created_at FROM policy ORDER BY name ASC"

    case query(sql, []) do
      {:ok, rows} ->
        {:ok,
         Enum.map(rows, fn [name, kind, rule_json, status, created_at] ->
           rule = parse_json(rule_json)

           %{
             name: name,
             kind: kind,
             status: status,
             scope: if(is_binary(rule["scope"]), do: rule["scope"], else: nil),
             approvers: approver_names(rule["approvers"]),
             created_at: created_at
           }
         end)}

      _ ->
        :unavailable
    end
  end

  defp approver_names(approvers) when is_list(approvers),
    do: Enum.filter(approvers, &is_binary/1)

  defp approver_names(_), do: []

  defp parse_json(s) when is_binary(s) do
    case Jason.decode(s) do
      {:ok, m} when is_map(m) -> m
      _ -> %{}
    end
  end

  defp parse_json(_), do: %{}

  defp query(sql, params), do: TournamentUi.Db.query(sql, params)
end
