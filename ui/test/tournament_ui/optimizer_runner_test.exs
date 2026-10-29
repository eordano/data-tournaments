defmodule TournamentUi.OptimizerRunnerTest do
  use ExUnit.Case, async: false
  alias TournamentUi.OptimizerRunner

  @moduletag :tmp_dir

  test "only one optimizer runs at a time per rubric_lock", %{tmp_dir: tmp_dir} do
    fake = Path.join(tmp_dir, "slow.sh")
    File.write!(fake, "#!/bin/sh\nsleep 3\n")
    File.chmod!(fake, 0o755)
    {:ok, _} = OptimizerRunner.start(fake, [], parent: self(), rubric_lock: "shared")

    assert {:error, :already_running} =
             OptimizerRunner.start(fake, [], parent: self(), rubric_lock: "shared")
  end
end
