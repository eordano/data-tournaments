defmodule TournamentUi.CampaignAutomationCli do
  @moduledoc "Process boundary for the Python-owned enqueue/retry mutations; the session actor is installed only in the child process."

  def run(args, opts) when is_list(args) and is_list(opts) do
    actor = Keyword.fetch!(opts, :actor)
    identity_source = Keyword.fetch!(opts, :identity_source)

    System.cmd(
      "python3",
      ["-m", "bin.campaign_automation" | args],
      cd: TournamentUi.Paths.repo_root(),
      stderr_to_stdout: true,
      env: [
        {"DT_OPERATOR", actor},
        {"DT_IDENTITY_SOURCE", identity_source}
      ]
    )
    |> case do
      {output, 0} -> {:ok, output}
      {output, status} -> {:error, "Automation refused (exit #{status}): #{last_line(output)}"}
    end
  rescue
    error -> {:error, "Automation failed to start: #{Exception.message(error)}"}
  end

  defp last_line(output) do
    output
    |> String.trim()
    |> String.split("\n", trim: true)
    |> List.last()
    |> Kernel.||("engine refused without diagnostic output")
  end
end
