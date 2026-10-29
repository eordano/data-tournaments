defmodule TournamentUiWeb.Layouts do
  use TournamentUiWeb, :html
  embed_templates "layouts/*"

  attr :flash, :map, required: true
  attr :id, :string, default: "flash"

  def flash_group(assigns) do
    ~H"""
    <div id={@id} aria-live="polite">
      <p :for={kind <- [:info, :error]} :if={Phoenix.Flash.get(@flash, kind)} class="panel mb-4">
        {Phoenix.Flash.get(@flash, kind)}
      </p>
      <p
        id="connection-state"
        hidden
        phx-disconnected={JS.remove_attribute("hidden")}
        phx-connected={JS.set_attribute({"hidden", ""})}
        role="status"
        class="panel mb-4"
      >
        Reconnecting…
      </p>
    </div>
    """
  end
end
