defmodule TournamentUi.CampaignsCli do
  @moduledoc """
  Authenticated process boundary for legacy campaign-round mutations.

  Browser callers must supply a signed, revalidated campaign principal. Both identity
  variables are explicitly cleared when one is absent so the service account can never
  become a browser principal through environment inheritance.
  """

  def run(args, opts) when is_list(args) and is_list(opts) do
    actor = Keyword.get(opts, :actor)
    source = Keyword.get(opts, :identity_source)

    env =
      if is_binary(actor) and actor != "" and is_binary(source) and source != "" do
        [{"DT_OPERATOR", actor}, {"DT_IDENTITY_SOURCE", source}]
      else
        [{"DT_OPERATOR", nil}, {"DT_IDENTITY_SOURCE", nil}]
      end

    [cmd | pre_args] = String.split(cli_cmd(), " ", trim: true)

    System.cmd(cmd, pre_args ++ args,
      stderr_to_stdout: true,
      cd: TournamentUi.Paths.repo_root(),
      env: env
    )
  rescue
    error -> {"Campaign action failed: #{Exception.message(error)}", 1}
  end

  defp cli_cmd, do: System.get_env("CAMPAIGNS_CLI_CMD") || "python3 bin/campaigns.py"
end
