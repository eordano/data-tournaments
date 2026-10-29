defmodule TournamentUi.Domains do
  @moduledoc "Read-only adapter over the `domain` table; writes go through `bin/domains.py` so Langfuse and SQLite stay atomic."

  defmodule Spec do
    defstruct [
      :project_context,
      :stats_available,
      :id,
      :name,
      :description,
      :generator_prompt,
      :judge_prompt,
      :rubric,
      :corpus_source,
      :status,
      :created_at,
      :match_count,
      :pending_human,
      :pending_llm,
      :completed_human,
      :completed_llm,
      :error_count,
      :last_activity
    ]
  end

  @doc "All active domains, newest first; evaluation statistics are optional."
  def list, do: read_domains("WHERE d.status='active'", "ORDER BY d.created_at DESC", [])

  @doc "Single domain by name, or nil."
  def get(name) when is_binary(name),
    do: read_domains("WHERE d.name = ?", "", [name]) |> List.first()

  defp read_domains(where, order, params) do
    {rows, available} =
      case query(domain_stats_sql(where, order), params) do
        {:ok, rows} ->
          {rows, true}

        _ ->
          sql = """
          SELECT d.id, d.name, d.description, d.generator_prompt, d.judge_prompt,
                 d.rubric, d.corpus_source, d.status, d.created_at,
                 0, 0, 0, 0, 0, 0, NULL
          FROM domain d #{where} #{order}
          """

          case query(sql, params) do
            {:ok, rows} -> {rows, false}
            _ -> {[], false}
          end
      end

    contexts = project_contexts()

    Enum.map(rows, fn row ->
      domain = decode(row)
      %{domain | project_context: Map.get(contexts, domain.id), stats_available: available}
    end)
  end

  @doc "Project and goal from explicit recorded links only; never inferred from names."
  def project_contexts do
    sql = """
    SELECT l.domain_id, p.name, p.description, c.id, c.name, c.objective
    FROM campaign_domain_link l
    JOIN campaign c ON c.id = l.campaign_id
    JOIN project p ON p.id = c.project_id
    """

    case query(sql, []) do
      {:ok, rows} ->
        Map.new(rows, fn [domain_id, project, description, campaign_id, campaign, goal] ->
          {domain_id,
           %{
             project: project,
             project_description: description,
             campaign_id: campaign_id,
             campaign: campaign,
             goal: goal
           }}
        end)

      _ ->
        %{}
    end
  end

  defp domain_stats_sql(where, order) do
    """
    SELECT d.id, d.name, d.description, d.generator_prompt, d.judge_prompt,
           d.rubric, d.corpus_source, d.status, d.created_at,
           COUNT(DISTINCT p.match_id) AS match_count,
           COALESCE(SUM(CASE WHEN p.status='pending' AND c.rater_type='human' THEN 1 ELSE 0 END), 0),
           COALESCE(SUM(CASE WHEN p.status='pending' AND c.rater_type='llm' THEN 1 ELSE 0 END), 0),
           COALESCE(SUM(CASE WHEN p.status='done' AND c.rater_type='human' THEN 1 ELSE 0 END), 0),
           COALESCE(SUM(CASE WHEN p.status='done' AND c.rater_type='llm' THEN 1 ELSE 0 END), 0),
           COALESCE(SUM(CASE WHEN p.status='error' THEN 1 ELSE 0 END), 0),
           MAX(COALESCE(p.completed_at, p.created_at)) AS last_activity
    FROM domain d
    LEFT JOIN pending_judgement p ON p.domain_id = d.id
    LEFT JOIN job_configuration c ON c.id = p.config_id
    #{where}
    GROUP BY d.id
    #{order}
    """
  end

  defp decode([
         id,
         name,
         description,
         gen,
         jud,
         rubric,
         source_json,
         status,
         created_at,
         match_count,
         pending_human,
         pending_llm,
         completed_human,
         completed_llm,
         error_count,
         last_activity
       ]) do
    %Spec{
      id: id,
      name: name,
      description: description,
      generator_prompt: gen,
      judge_prompt: jud,
      rubric: rubric,
      corpus_source: parse_json(source_json),
      status: status,
      created_at: created_at,
      match_count: match_count || 0,
      pending_human: pending_human || 0,
      pending_llm: pending_llm || 0,
      completed_human: completed_human || 0,
      completed_llm: completed_llm || 0,
      error_count: error_count || 0,
      last_activity: last_activity
    }
  end

  defp parse_json(s) when is_binary(s) do
    case Jason.decode(s) do
      {:ok, m} -> m
      _ -> %{}
    end
  end

  defp parse_json(_), do: %{}

  defp query(sql, params), do: TournamentUi.Db.query(sql, params, busy_timeout: false)
end
