defmodule TournamentUi.SweepGraphTest do
  use ExUnit.Case, async: true

  alias TournamentUi.SweepGraph

  @configs Path.expand("../../../configs/sweeps", __DIR__)

  test "every example config round-trips through the graph unchanged" do
    for file <- Path.wildcard(Path.join(@configs, "*.json")) do
      spec = file |> File.read!() |> Jason.decode!()
      nodes = SweepGraph.from_spec(spec)
      assert SweepGraph.to_spec(nodes, spec["kind"]) == spec, "round-trip drift in #{file}"
    end
  end

  test "add_lens and remove_node change the compiled panel" do
    spec =
      @configs |> Path.join("featuresweep-foundry.json") |> File.read!() |> Jason.decode!()

    nodes = spec |> SweepGraph.from_spec() |> SweepGraph.add_lens()
    compiled = SweepGraph.to_spec(nodes, "featuresweep")
    assert length(get_in(compiled, ["panel", "lenses"])) == 3

    [extra | _] =
      nodes |> Enum.filter(&(&1.type == :lens)) |> Enum.sort_by(& &1.y) |> Enum.take(-1)

    compiled2 =
      nodes |> SweepGraph.remove_node(extra.id) |> SweepGraph.to_spec("featuresweep")

    assert length(get_in(compiled2, ["panel", "lenses"])) == 2
  end

  test "toggle_human off compiles to an all_lenses quorum with no human leg" do
    spec =
      @configs |> Path.join("featuresweep-foundry.json") |> File.read!() |> Jason.decode!()

    compiled =
      spec
      |> SweepGraph.from_spec()
      |> SweepGraph.toggle_human()
      |> SweepGraph.to_spec("featuresweep")

    refute get_in(compiled, ["panel", "human"])
    assert get_in(compiled, ["panel", "quorum"]) == "all_lenses"
  end
end
