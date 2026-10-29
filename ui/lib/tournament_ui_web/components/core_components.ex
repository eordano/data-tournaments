defmodule TournamentUiWeb.CoreComponents do
  use Phoenix.Component
  alias TournamentUiWeb.Layouts

  attr :current, :atom, required: true
  attr :flash, :map, required: true
  attr :title, :string, default: ""
  slot :title_actions
  slot :inner_block, required: true

  def workspace_page(assigns) do
    ~H"""
    <div class="workspace-frame">
      <a class="skip-link" href="#main-content">Skip to content</a>
      <nav class="workspace-nav" aria-label="Main navigation">
        <.link navigate="/projects" class="workspace-brand">
          <img src="/images/decentraland-mark.svg" width="28" height="28" alt="Decentraland" />
          <span>Workflows</span>
        </.link>
        <div class="workspace-breadcrumbs">{render_slot(@title_actions)}</div>
        <form action="/auth/logout" method="post">
          <input type="hidden" name="_csrf_token" value={Plug.CSRFProtection.get_csrf_token()} />
          <input type="hidden" name="_method" value="delete" />
          <button class="secondary">Sign out</button>
        </form>
      </nav>
      <main id="main-content" class="workspace-shell">
        <Layouts.flash_group flash={@flash} />
        <header class="page-heading">
          <h1>{@title}</h1>
        </header>
        {render_slot(@inner_block)}
      </main>
    </div>
    """
  end

  attr :field, Phoenix.HTML.FormField, required: true
  attr :type, :string, default: "text"
  attr :label, :string, required: true
  attr :options, :list, default: []
  attr :rest, :global, include: ~w(required placeholder maxlength disabled)

  def input(assigns) do
    ~H"""
    <label class="grid gap-2 text-sm" for={@field.id}>
      <span>{@label}</span>
      <%= case @type do %>
        <% "textarea" -> %>
          <textarea id={@field.id} name={@field.name} rows="4" {@rest}>{@field.value}</textarea>
        <% "select" -> %>
          <select id={@field.id} name={@field.name} {@rest}>
            {Phoenix.HTML.Form.options_for_select(@options, @field.value)}
          </select>
        <% _ -> %>
          <input id={@field.id} name={@field.name} type={@type} value={@field.value} {@rest} />
      <% end %>
    </label>
    """
  end
end
