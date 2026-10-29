defmodule TournamentUi.AgentLog do
  @moduledoc "Merge transport fragments before interpreting Hermes terminal output."
  alias TournamentUi.TerminalOutput

  def clean(body) do
    body
    |> String.replace(~r/(?:\e|\^\[)(?:\]|P).*?(?:\e\\|\a)/s, "")
    |> String.replace(~r/(?:\e|\^\[)\[[0-?]*[ -\/]*[@-~]/, "")
    |> String.replace(~r/\e[78c]|\[0m|\^M|\r/, "")
    |> String.replace(~r/�+/, "")
    |> String.replace(~r/^\s*\$\s+/m, "$ ")
    |> String.trim()
  end

  def title(body) do
    if Regex.match?(~r/^\$\s/m, clean(body)), do: "Command", else: "Agent output"
  end

  def groups([]), do: []

  def groups(entries) do
    # Chunks can split a filename or an ANSI sequence. Never insert separators.
    body = entries |> Enum.map_join(& &1.body) |> TerminalOutput.normalize()
    setup? = String.contains?(body, "SeaBIOS")

    initial = %{
      groups: [],
      title: if(setup?, do: "VM setup", else: "Agent activity"),
      setup: setup?,
      lines: [],
      attempt: 0,
      explicit: false,
      step: 0
    }

    body
    |> String.split("\n")
    |> Enum.reduce(initial, &line/2)
    |> flush()
    |> Map.fetch!(:groups)
    |> Enum.reverse()
    |> Enum.with_index(1)
    |> Enum.map_reduce(%{}, fn {group, n}, style ->
      {segments, style} = TerminalOutput.parse(group.body, style)
      {Map.merge(group, %{id: "turn-#{n}", body: clean(group.body), segments: segments}), style}
    end)
    |> elem(0)
  end

  defp line(line, state) do
    text = clean(line)

    cond do
      String.contains?(text, "live output capped after") ->
        state = flush(state)

        %{
          state
          | title: "Live log limit reached",
            setup: false,
            lines: [
              "This attempt's older runner stopped streaming progress. The agent may still be running; its final output will be recorded when it ends."
            ]
        }

      String.contains?(text, "SeaBIOS (version") ->
        state = flush(state)

        %{
          state
          | title: "VM setup",
            setup: true,
            lines: [line],
            attempt: state.attempt + 1,
            explicit: false,
            step: 0
        }

      Regex.match?(~r/Making API call #\d+\/\d+/, text) ->
        [_, turn, limit] = Regex.run(~r/Making API call #(\d+)\/(\d+)/, text)
        state = flush(state)
        %{state | title: "Turn #{turn} / #{limit}", setup: false, lines: [line], explicit: true}

      Regex.match?(~r/^preparing \w+/, text) and not state.explicit ->
        state = flush(state)

        %{
          state
          | title: "Tool step #{state.step + 1}",
            setup: false,
            step: state.step + 1,
            lines: [line]
        }

      Regex.match?(
        ~r/^(?:\[.*?\]\s*)?(?:Stopping|Stopped|Finished) (?:Run sandboxed hermes|target)/,
        text
      ) and not state.setup ->
        state = flush(state)
        %{state | title: "VM shutdown", setup: true, lines: [line]}

      true ->
        %{state | lines: [line | state.lines]}
    end
  end

  defp flush(state) do
    body = state.lines |> Enum.reverse() |> Enum.join("\n") |> String.trim()

    if body == "" do
      state
    else
      group = %{title: state.title, body: body, setup: state.setup, attempt: state.attempt}
      %{state | groups: [group | state.groups], lines: []}
    end
  end
end
