defmodule TournamentUi.TerminalOutputTest do
  use ExUnit.Case, async: true
  alias TournamentUi.TerminalOutput

  test "standard and bright foregrounds, backgrounds, emphasis and resets" do
    {segments, state} =
      TerminalOutput.parse("\e[1;31;44mfailed\e[22;39;49m plain\e[92mok\e[0m done")

    assert state == %{}
    assert Enum.map(segments, & &1.text) == ["failed", " plain", "ok", " done"]
    assert Enum.at(segments, 0).style == "color:#cd3131;background-color:#2472c8;font-weight:700"
    assert Enum.at(segments, 1).style == ""
    assert Enum.at(segments, 2).style == "color:#23d18b"
    assert Enum.at(segments, 3).style == ""
  end

  test "256-color and RGB forms are bounded and colon forms retain their colors" do
    {segments, _} =
      TerminalOutput.parse(
        "\e[38;5;196mred\e[48;5;244mgray\e[38;2;12;34;56mrgb\e[38:2::1:2:3mcolon\e[38;2;999;0;0munchanged"
      )

    assert Enum.at(segments, 0).style == "color:rgb(255, 0, 0)"
    assert Enum.at(segments, 1).style =~ "background-color:rgb(128, 128, 128)"
    assert Enum.at(segments, 2).style =~ "color:rgb(12, 34, 56)"
    assert Enum.at(segments, 3).style =~ "color:rgb(1, 2, 3)"
    assert Enum.at(segments, 4).style == Enum.at(segments, 3).style
  end

  test "inverse, dim, italic, underline and strike have independent resets" do
    {segments, state} = TerminalOutput.parse("\e[2;3;4;7;9mstyled\e[22;23;24;27;29mplain")
    assert hd(segments).style =~ "color:#101820;background-color:#dce6f0"
    assert hd(segments).style =~ "text-decoration:underline line-through"
    assert hd(segments).style =~ "opacity:0.65"
    assert hd(segments).style =~ "font-style:italic"
    assert List.last(segments).style == ""
    assert state == %{}
  end

  test "HTML stays text, OSC links are inert and cursor sequences do not leak" do
    {segments, _} =
      TerminalOutput.parse(
        "\e]8;;javascript:alert(1)\a\e[31m<script>alert(1)</script>\e]8;;\a\e[?25l\e[2K"
      )

    document =
      segments
      |> TerminalOutput.render()
      |> Phoenix.HTML.safe_to_string()
      |> LazyHTML.from_fragment()

    assert LazyHTML.filter(document, "script, a, img") |> LazyHTML.to_tree() == []

    assert LazyHTML.filter(document, "span[style='color:#cd3131']") |> LazyHTML.text() ==
             "<script>alert(1)</script>"

    assert Enum.map_join(segments, & &1.text) == "<script>alert(1)</script>"
  end

  test "truncated previews count visible Unicode text, not ANSI bytes" do
    {segments, _} = TerminalOutput.parse("\e[31m✓abc\e[32mdef")

    document =
      segments
      |> TerminalOutput.render(5)
      |> Phoenix.HTML.safe_to_string()
      |> LazyHTML.from_fragment()

    assert LazyHTML.text(document) == "✓abcd"
    assert LazyHTML.filter(document, "span[style='color:#0dbc79']") |> LazyHTML.text() == "d"
  end

  test "unfinished escapes are hidden until the next stream refresh" do
    assert TerminalOutput.parse("ready\e[38;2;") == {[%{text: "ready", style: ""}], %{}}
    assert TerminalOutput.parse("ready\e]8;;unfinished") == {[%{text: "ready", style: ""}], %{}}
  end
end
