defmodule TournamentUi.FixBranches do
  @moduledoc """
  Read-only adapter over `fix_branch`, `fix_branch_validation`, `fix_branch_review`
  (bin/fix_branches.py owns schema and writes; missing tables read as empty). `current?` means
  the latest validation tested the branch head; a branch is decidable only when `validated`,
  passing AND current, which Python enforces on write.
  """

  alias TournamentUi.{Db, Diff}

  @diff_cap 200_000

  @log_cap 100_000
  @log_head_cap 35_000
  @log_tail_cap @log_cap - @log_head_cap

  @osc_sequence ~r/\x1B\].*?(?:\x07|\x1B\\)/s
  @unterminated_osc_sequence ~r/\x1B\].*\z/s
  @csi_sequence ~r/\x1B\[[0-?]*[ -\/]*[@-~]/
  @escape_sequence ~r/\x1B[ -\/]*[@-~]/
  @terminal_control ~r/[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]/

  @branch_keys ~w(id finding_id workorder_ref repo_path branch_name base_sha head_sha patch_digest
                  status created_at updated_at)a
  @validation_keys ~w(id fix_branch_id tested_sha red_cmd red_intended red_observed green_cmd
                      green_total green_passed guard_total guard_passed passed log_digest
                      created_at)a
  @review_keys ~w(id fix_branch_id tested_sha reviewer decision rationale approval_event_id
                  created_at)a
  @ship_keys ~w(id fix_branch_id workflow_id tested_sha requested_by created_at)a
  @branch_columns Enum.join(@branch_keys, ", ")
  @validation_columns Enum.join(@validation_keys, ", ")
  @review_columns Enum.join(@review_keys, ", ")
  @ship_columns Enum.join(@ship_keys, ", ")

  @doc "All fix branches, newest first, each with `validation_summary` (`RED r/i GREEN g/t GUARD p/t` or `—`), `validation_passed` and `review_decision`."
  def list_branches do
    sql = "SELECT #{@branch_columns} FROM fix_branch ORDER BY id DESC"

    case query(sql, []) do
      {:ok, rows} ->
        validations = validations_by_branch()
        reviews = reviews_by_branch()

        Enum.map(rows, fn row ->
          branch = Db.row(row, @branch_keys)
          latest_v = validations |> Map.get(branch.id, []) |> List.last()
          latest_r = reviews |> Map.get(branch.id, []) |> List.last()

          Map.merge(branch, %{
            validation_summary: validation_summary(latest_v),
            validation_passed: latest_v != nil and latest_v.passed == 1,
            review_decision: latest_r && latest_r.decision
          })
        end)

      _ ->
        []
    end
  end

  @doc """
  One branch by id (nil when absent) with all `validations` and `reviews` oldest first, `current?`,
  and its patch read from `$DATA_TOURNAMENTS_HOME/branch-diffs/<patch_digest>.patch`.
  `diff_files` is parsed from the complete patch with the parser's independent per-file bounds;
  `changed_files` contains complete-patch counts. `diff` is only the #{@diff_cap}-byte bounded
  raw fallback and `diff_truncated?` describes that fallback, never the indexed file list.
  """
  def get_branch(id) when is_integer(id) do
    sql = "SELECT #{@branch_columns} FROM fix_branch WHERE id = ?"

    case query(sql, [id]) do
      {:ok, [row]} ->
        branch = Db.row(row, @branch_keys)
        validations = branch_validations(branch.id)
        latest = List.last(validations)
        raw_diff = read_raw_diff(branch.patch_digest)
        diff_files = Diff.parse_unified(raw_diff)
        {diff, truncated?} = cap_diff(raw_diff)

        Map.merge(branch, %{
          validations: validations,
          reviews: branch_reviews(branch.id),
          current?: latest != nil and latest.tested_sha == branch.head_sha,
          diff: diff,
          diff_files: diff_files,
          changed_files: parse_changed_files(raw_diff),
          diff_truncated?: truncated?,
          harness_tampered?: harness_tampered?(latest),
          authoring: branch_authoring(branch.id),
          ship: latest_ship("fix_branch_id", branch.id)
        })

      _ ->
        nil
    end
  end

  def get_branch(id) when is_binary(id) do
    case Integer.parse(id) do
      {n, ""} -> get_branch(n)
      _ -> nil
    end
  end

  def get_branch(_), do: nil

  @doc false
  def validation_summary(nil), do: "—"

  def validation_summary(%{red_cmd: nil, red_observed: nil, red_intended: nil} = v),
    do: "CHECKS #{v.green_passed}/#{v.green_total}"

  def validation_summary(v) do
    "RED #{v.red_observed}/#{v.red_intended} " <>
      "GREEN #{v.green_passed}/#{v.green_total} " <>
      "GUARD #{v.guard_passed}/#{v.guard_total}"
  end

  defp read_raw_diff(nil), do: nil
  defp read_raw_diff(""), do: nil

  defp read_raw_diff(patch_digest) do
    case System.get_env("DATA_TOURNAMENTS_HOME") do
      nil ->
        nil

      home ->
        path = Path.join([home, "branch-diffs", "#{patch_digest}.patch"])

        case File.read(path) do
          {:ok, text} -> text
          _ -> nil
        end
    end
  end

  defp cap_diff(nil), do: {nil, false}
  defp cap_diff(text), do: cap(text, @diff_cap)

  defp cap(text, limit) do
    if byte_size(text) > limit,
      do: {text |> binary_slice(0, limit) |> trim_partial_utf8(), true},
      else: {text, false}
  end

  defp trim_partial_utf8(bin) do
    if String.valid?(bin) or byte_size(bin) == 0 do
      bin
    else
      trim_partial_utf8(binary_slice(bin, 0, byte_size(bin) - 1))
    end
  end

  @doc false
  def parse_changed_files(nil), do: []

  def parse_changed_files(text) do
    text
    |> String.split("\n")
    |> Enum.reduce([], fn line, acc ->
      cond do
        String.starts_with?(line, "diff --git ") ->
          [%{path: diff_header_path(line), additions: 0, deletions: 0} | acc]

        acc == [] ->
          acc

        String.starts_with?(line, "+++") or String.starts_with?(line, "---") ->
          acc

        String.starts_with?(line, "+") ->
          [current | rest] = acc
          [%{current | additions: current.additions + 1} | rest]

        String.starts_with?(line, "-") ->
          [current | rest] = acc
          [%{current | deletions: current.deletions + 1} | rest]

        true ->
          acc
      end
    end)
    |> Enum.reverse()
  end

  defp diff_header_path(line) do
    case Regex.run(~r{^diff --git a/(.+) b/(.+)$}, line) do
      [_, _a, b] -> b
      _ -> String.trim_leading(line, "diff --git ")
    end
  end

  defp branch_authoring(branch_id) do
    sql =
      "SELECT id, fix_branch_id, backend, workorder_ref, base_sha, head_sha, " <>
        "patch_digest, provenance, created_at FROM branch_authoring " <>
        "WHERE fix_branch_id = ? ORDER BY id DESC LIMIT 1"

    case query(sql, [branch_id]) do
      {:ok, [row]} ->
        Db.row(
          row,
          ~w(id fix_branch_id backend workorder_ref base_sha head_sha patch_digest provenance created_at)a
        )

      _ ->
        nil
    end
  end

  defp latest_ship(column, value) do
    sql =
      "SELECT #{@ship_columns} FROM fix_branch_ship WHERE #{column} = ? ORDER BY id DESC LIMIT 1"

    case query(sql, [value]) do
      {:ok, [row]} -> Db.row(row, @ship_keys)
      _ -> nil
    end
  end

  @doc "The LATEST `fix_branch_ship` row for a Temporal workflow id, or nil (missing table/non-string id included)."
  def ship_for_workflow(workflow_id) when is_binary(workflow_id) and workflow_id != "",
    do: latest_ship("workflow_id", workflow_id)

  def ship_for_workflow(_), do: nil

  # bin/branch_validator.py refuses before running candidate code when base..head touches a
  # protected harness file, writing a passed=0 validation whose log starts 'HARNESS-TAMPERED:'.
  defp harness_tampered?(nil), do: false

  defp harness_tampered?(validation) do
    case read_log(validation.log_digest) do
      {:ok, excerpt} -> String.starts_with?(excerpt.head, "HARNESS-TAMPERED")
      _ -> false
    end
  end

  @doc """
  Validation log by digest from `$DATA_TOURNAMENTS_HOME/branch-logs/<digest>.log`, then the CAS
  `cas/sha256/<2hex>/<hex>`. Returns `{:ok, excerpt}` or `:not_found`; `excerpt` contains a
  terminal-control-free `head`, an optional decisive `tail`, truncation/omission metadata, and
  never more than #{@log_cap} rendered bytes. The source file remains complete in storage.
  """
  def read_log(digest) when is_binary(digest) and digest != "" do
    case System.get_env("DATA_TOURNAMENTS_HOME") do
      nil ->
        :not_found

      home ->
        [
          Path.join([home, "branch-logs", "#{digest}.log"]),
          Path.join([home, "cas", "sha256", String.slice(digest, 0, 2), digest])
        ]
        |> Enum.find_value(:not_found, fn path ->
          case File.read(path) do
            {:ok, text} ->
              {:ok, log_excerpt(text)}

            _ ->
              nil
          end
        end)
    end
  end

  def read_log(_), do: :not_found

  defp log_excerpt(text) do
    {text, terminal_noise_removed?} = normalize_log(text)

    if byte_size(text) <= @log_cap do
      %{
        head: text,
        tail: nil,
        truncated?: false,
        omitted_bytes: 0,
        terminal_noise_removed?: terminal_noise_removed?
      }
    else
      head = utf8_prefix(text, @log_head_cap)
      tail = utf8_suffix(text, @log_tail_cap)

      %{
        head: head,
        tail: tail,
        truncated?: true,
        omitted_bytes: byte_size(text) - byte_size(head) - byte_size(tail),
        terminal_noise_removed?: terminal_noise_removed?
      }
    end
  end

  defp normalize_log(text) do
    valid = String.replace_invalid(text, "�")

    cleaned =
      valid
      |> String.replace(@osc_sequence, "")
      |> String.replace(@unterminated_osc_sequence, "")
      |> String.replace(@csi_sequence, "")
      |> String.replace(@escape_sequence, "")
      |> String.replace(@terminal_control, "")
      |> String.replace("\r\n", "\n")
      |> String.replace("\r", "\n")

    {cleaned, cleaned != text}
  end

  defp utf8_prefix(text, limit),
    do: text |> binary_slice(0, limit) |> trim_partial_utf8()

  defp utf8_suffix(text, limit) do
    size = byte_size(text)
    start = max(size - limit, 0)
    text |> binary_slice(start, size - start) |> trim_partial_utf8_start()
  end

  defp trim_partial_utf8_start(bin) do
    if String.valid?(bin) or byte_size(bin) == 0 do
      bin
    else
      trim_partial_utf8_start(binary_slice(bin, 1, byte_size(bin) - 1))
    end
  end

  defp validations_by_branch do
    sql = "SELECT #{@validation_columns} FROM fix_branch_validation ORDER BY id"

    Db.rows(query(sql, []), @validation_keys) |> Enum.group_by(& &1.fix_branch_id)
  end

  defp branch_validations(branch_id) do
    sql =
      "SELECT #{@validation_columns} FROM fix_branch_validation " <>
        "WHERE fix_branch_id = ? ORDER BY id"

    Db.rows(query(sql, [branch_id]), @validation_keys)
  end

  defp reviews_by_branch do
    sql = "SELECT #{@review_columns} FROM fix_branch_review ORDER BY id"

    Db.rows(query(sql, []), @review_keys) |> Enum.group_by(& &1.fix_branch_id)
  end

  defp branch_reviews(branch_id) do
    sql =
      "SELECT #{@review_columns} FROM fix_branch_review " <>
        "WHERE fix_branch_id = ? ORDER BY id"

    Db.rows(query(sql, [branch_id]), @review_keys)
  end

  defp query(sql, params), do: Db.query(sql, params)
end
