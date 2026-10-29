defmodule TournamentUi.Paths do
  @moduledoc "Path resolver: DATA_TOURNAMENTS_HOME (state root), DATA_TOURNAMENTS_BIN (harness scripts), DATA_TOURNAMENTS_CONFIGS (config JSON, default $REPO/configs), TOURNAMENT_BROWSE_ROOTS (':'-separated browsable roots)."

  def home, do: System.get_env("DATA_TOURNAMENTS_HOME") || "/tmp/data-tournaments"

  @doc "Checkout root every bin/ shell-out runs from: DATA_TOURNAMENTS_REPO, else this checkout."
  def repo_root, do: System.get_env("DATA_TOURNAMENTS_REPO") || Path.expand("../../..", __DIR__)

  def domain_builder_script,
    do: System.get_env("DOMAIN_BUILDER_SCRIPT") || "bin/domain_builder_cli.py"

  @doc "Run a whitespace-split command line plus `args` from `repo_root/0`; supports explicit `System.cmd/3` options such as a per-child identity environment."
  def run(cmd_line, args, opts \\ []) do
    [cmd | pre] = String.split(cmd_line, " ", trim: true)
    defaults = [stderr_to_stdout: true, cd: repo_root()]
    System.cmd(cmd, pre ++ args, Keyword.merge(defaults, opts))
  end

  def bin,
    do:
      System.get_env("DATA_TOURNAMENTS_BIN") ||
        Path.expand("~/projects/data-tournaments/bin")

  def configs_dir do
    System.get_env("DATA_TOURNAMENTS_CONFIGS") ||
      Path.expand("~/projects/data-tournaments/configs")
  end

  def runs_dir, do: Path.join(home(), "runs")
  def sessions_dir, do: Path.join(home(), "sessions")
  def uploads_dir, do: Path.join(home(), "uploads")

  def harness, do: Path.join(bin(), "hermes-harness.sh")

  def run_script, do: Path.join(bin(), "run-tournament.py")

  def ensure_dirs! do
    for d <- [home(), configs_dir(), runs_dir(), sessions_dir(), uploads_dir()] do
      File.mkdir_p!(d)
    end
  end
end
