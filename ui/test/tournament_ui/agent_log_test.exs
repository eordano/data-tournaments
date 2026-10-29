defmodule TournamentUi.AgentLogTest do
  use ExUnit.Case, async: true
  alias TournamentUi.AgentLog

  test "terminal formatting is removed while commands and failures remain" do
    body = "[0m^[[?7h^[[0m  ��� ���� $         find src -name *.cs  0.7s [exit 123]^M\r\n^[[0m"
    assert AgentLog.clean(body) == "$ find src -name *.cs  0.7s [exit 123]"
    assert AgentLog.title(body) == "Command"
    assert AgentLog.clean("\e[31mAPI failed\e[0m") == "API failed"
  end

  test "merge fragments before parsing exact turns and hide VM lifecycle" do
    chunks = [
      "\e[",
      "0mSeaBIOS (version test)\nBooting kernel\n",
      "Making API call #1/180...\n$ read So",
      "cial.cs\nresult\nMaking API call #2/180...\n$ test\nfailed\n[ OK ] Finished Run sandboxed hermes\nPower down"
    ]

    groups = AgentLog.groups(Enum.map(chunks, &%{body: &1}))

    assert Enum.map(groups, & &1.title) == [
             "VM setup",
             "Turn 1 / 180",
             "Turn 2 / 180",
             "VM shutdown"
           ]

    assert hd(groups).setup
    assert List.last(groups).setup
    assert Enum.at(groups, 1).body =~ "$ read Social.cs"
    assert Enum.at(groups, 2).body =~ "failed"
    refute Enum.at(groups, 2).setup
  end

  test "historical tool steps are not invented model turns; retries remain separate" do
    body =
      "SeaBIOS (version test)\nboot\npreparing read_file\nread One.cs\npreparing terminal\n$ test\nSeaBIOS (version test)\nboot\npreparing terminal\n$ retry"

    groups = AgentLog.groups([%{body: body}])

    assert Enum.map(groups, & &1.title) == [
             "VM setup",
             "Tool step 1",
             "Tool step 2",
             "VM setup",
             "Tool step 1"
           ]

    assert List.last(groups).attempt == 2
    refute Enum.any?(groups, &String.starts_with?(&1.title, "Turn"))
  end

  test "OSC terminal metadata is hidden even across chunks" do
    assert [%{body: "Reading file"}] =
             AgentLog.groups([%{body: "\e]3008;user=root"}, %{body: ";pid=1\e\\Reading file"}])
  end

  test "a live log limit remains visible outside collapsed setup" do
    groups =
      AgentLog.groups([
        %{
          body:
            "SeaBIOS (version test)\n[... live output capped after 32768 bytes; bounded evidence retains head and tail ...]"
        }
      ])

    assert [%{setup: true}, %{setup: false, title: "Live log limit reached"}] = groups
  end

  test "colors survive fragment and turn boundaries without changing plain text" do
    groups =
      AgentLog.groups(
        Enum.map(
          [
            "Making API call #1/180...\n\e[3",
            "1mfailed\nMaking API call #2/180...\nstill red\e[0",
            "m\nplain"
          ],
          &%{body: &1}
        )
      )

    assert length(groups) == 2
    assert hd(groups).body == "Making API call #1/180...\nfailed"
    second = Enum.at(groups, 1)
    assert hd(second.segments).style == "color:#cd3131"
    assert hd(second.segments).text =~ "still red"
    assert List.last(second.segments).style == ""
    refute second.body =~ "\e"
  end
end
