defmodule TournamentUi.CampaignLoopCli do
  @moduledoc "Process boundary for the Python campaign state machine; an invite-authenticated actor is installed only in the child process and Python records its identity source."

  def run(args, opts \\ []) when is_list(args) do
    [cmd | pre_args] = String.split(cli_cmd(), " ", trim: true)

    env =
      case Keyword.get(opts, :actor) do
        actor when is_binary(actor) and actor != "" ->
          [
            {"DT_OPERATOR", actor},
            {"DT_IDENTITY_SOURCE", Keyword.get(opts, :identity_source, "campaign_session")}
          ]

        _ ->
          # System.cmd/3 otherwise inherits the service-wide operator. An anonymous
          # browser call must stay anonymous across the process boundary.
          [{"DT_OPERATOR", nil}, {"DT_IDENTITY_SOURCE", nil}]
      end

    case System.cmd(cmd, pre_args ++ args,
           stderr_to_stdout: true,
           cd: TournamentUi.Paths.repo_root(),
           env: env
         ) do
      {output, 0} ->
        {:ok, output}

      {output, status} ->
        {:error, "Campaign action failed (exit #{status}): #{last_error_line(output)}"}
    end
  rescue
    error -> {:error, "Campaign action failed: #{Exception.message(error)}"}
  end

  def run_json(args, opts \\ []) do
    with {:ok, output} <- run(args, opts),
         {:ok, payload} <- Jason.decode(output) do
      {:ok, payload}
    else
      {:error, %Jason.DecodeError{}} ->
        {:error, "Campaign action returned an invalid response."}

      {:error, reason} ->
        {:error, reason}
    end
  end

  def last_error_line(output) do
    case output |> String.trim() |> String.split("\n", trim: true) |> List.last() do
      nil -> "engine refused without diagnostic output"
      line -> String.replace(line, ~r/^\w+(\.\w+)*Error: /, "")
    end
  end

  defp cli_cmd,
    do: System.get_env("CAMPAIGN_LOOP_CLI_CMD") || "python3 -m bin.campaign_loop"
end
