defmodule TournamentUiWeb.JudgementExportController do
  @moduledoc """
  /api/judgements/export — JSONL (one object per line, `application/x-ndjson`, filename
  `judgements-<scope>.jsonl`) filtered by `rubric` (default: every pair rubric from
  `Judgement.pair_rubrics/0`, the same set /results renders — no rubric name lives here),
  `rater_type` ("human" | "llm" | "agent" | "programmatic") and `domain`.
  """
  use TournamentUiWeb, :controller
  alias TournamentUi.Judgement

  def export(conn, params) do
    rubrics = requested_rubrics(Map.get(params, "rubric"))
    rater_type = sanitize_rater_type(Map.get(params, "rater_type"))
    domain = normalize_domain(Map.get(params, "domain"))

    records = Judgement.export_records(rubrics: rubrics, rater_type: rater_type, domain: domain)

    body =
      records
      |> Enum.map(&Jason.encode!/1)
      |> Enum.join("\n")
      |> case do
        "" -> ""
        s -> s <> "\n"
      end

    conn
    |> put_resp_content_type("application/x-ndjson")
    |> put_resp_header(
      "content-disposition",
      ~s|attachment; filename="#{filename(rubrics, rater_type)}"|
    )
    |> send_resp(200, body)
  end

  defp requested_rubrics(nil), do: Judgement.pair_rubrics()

  defp requested_rubrics(name) when is_binary(name) do
    if String.trim(name) == "", do: Judgement.pair_rubrics(), else: [name]
  end

  defp filename(rubrics, rater_type) do
    scope =
      case rubrics do
        [one] -> one
        _ -> "pair-rubrics"
      end

    rater = if rater_type, do: "-#{rater_type}", else: ""
    "judgements-#{scope}#{rater}.jsonl"
  end

  defp sanitize_rater_type(nil), do: nil

  defp sanitize_rater_type(s) when is_binary(s) do
    if s in ~w(human llm agent programmatic), do: s, else: nil
  end

  defp normalize_domain(nil), do: nil
  defp normalize_domain(value), do: if(String.trim(value) == "", do: nil, else: value)
end
