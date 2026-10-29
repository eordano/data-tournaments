defmodule TournamentUiWeb.FlowLive do
  use TournamentUiWeb, :live_view
  alias TournamentUi.{ProjectFlow, CampaignAutomation, Judgement, Standings}
  alias TournamentUiWeb.SafeMarkdown

  @impl true
  def mount(_params, _session, socket) do
    if connected?(socket), do: :timer.send_interval(3_000, :refresh)

    {:ok,
     assign(socket,
       project: nil,
       campaign: nil,
       order: nil,
       run: nil,
       pair: nil,
       params: %{},
       review_form: nil,
       busy: false,
       error: nil,
       title: "Projects",
       current_agents: [],
       source_catalog: ProjectFlow.source_catalog(),
       source_mode: "catalog",
       selected_source: nil,
       attached_source: nil,
       source_options: [],
       provider_options: [],
       picker_form:
         to_form(%{"kind" => "repository", "provider" => "", "q" => "", "catalog_id" => ""},
           as: :source
         ),
       project_form: to_form(%{"name" => "", "description" => ""}, as: :project),
       source_form:
         to_form(%{"name" => "", "kind" => "repository", "locator" => "", "content" => ""},
           as: :source
         ),
       campaign_form: to_form(%{"name" => "", "objective" => ""}, as: :campaign)
     )
     |> source_picker(%{"kind" => "repository", "provider" => "", "q" => "", "catalog_id" => ""})}
  end

  @impl true
  def handle_params(params, _uri, socket),
    do: {:noreply, socket |> assign(:params, params) |> load()}

  @impl true
  def handle_info(:refresh, socket), do: {:noreply, load(socket)}

  @impl true
  def handle_event("project", %{"project" => data}, socket), do: write(socket, "project", data)

  def handle_event("source", %{"source" => data}, socket),
    do: write(socket, "source", Map.put(data, "project", socket.assigns.project.name))

  def handle_event("inspect_source", %{"id" => id}, socket) do
    source = Enum.find(ProjectFlow.sources(socket.assigns.project.id), &(to_string(&1.id) == id))
    {:noreply, assign(socket, :attached_source, source)}
  end

  def handle_event("source_mode", %{"mode" => mode}, socket) when mode in ["catalog", "text"],
    do: {:noreply, assign(socket, :source_mode, mode)}

  def handle_event("source_picker", %{"source" => data}, socket),
    do: {:noreply, source_picker(socket, data)}

  def handle_event("reload_sources", _, socket),
    do:
      {:noreply,
       socket
       |> assign(:source_catalog, ProjectFlow.source_catalog())
       |> source_picker(socket.assigns.picker_form.params)}

  def handle_event("campaign", %{"campaign" => data}, socket),
    do: write(socket, "campaign", Map.put(data, "project", socket.assigns.project.name))

  def handle_event("start", _, socket),
    do: write(socket, "start", %{"campaign" => socket.assigns.campaign.name})

  def handle_event("retry", _, socket),
    do: write(socket, "retry", %{"run_id" => socket.assigns.run.id})

  def handle_event("pull_request", _, socket),
    do:
      write(socket, "pull_request", %{
        "campaign" => socket.assigns.campaign.name,
        "item_id" => socket.assigns.order.id
      })

  def handle_event("review_change", %{"review" => data}, socket),
    do: {:noreply, assign(socket, :review_form, to_form(data, as: :review))}

  def handle_event("human_review", %{"review" => data}, socket) do
    order = socket.assigns.order

    if order && Map.get(order, :dispatch) do
      write(
        socket,
        "human_review",
        Map.merge(data, %{
          "campaign" => socket.assigns.campaign.name,
          "item_id" => order.id,
          "dispatch_id" => order.dispatch.id
        })
      )
    else
      {:noreply, assign(socket, :error, "This work order has no human handoff")}
    end
  end

  def handle_event("judge", %{"verdict" => verdict, "pair" => pair_id}, socket) do
    pair = socket.assigns.pair
    scope = socket.assigns.current_scope

    if pair && to_string(pair.id) == pair_id &&
         ProjectFlow.allowed?(socket.assigns.campaign, scope) do
      case Judgement.submit_human(pair.id, verdict, "mid",
             rater_id: scope.actor_id,
             identity_source: scope.identity_source
           ) do
        {:ok, _} ->
          Standings.materialise()
          {:noreply, load(socket)}

        {:error, reason} ->
          {:noreply, assign(socket, :error, inspect(reason))}
      end
    else
      {:noreply,
       assign(socket, :error, "This comparison changed or you do not have permission to judge it")}
    end
  end

  defp write(%{assigns: %{busy: true}} = socket, _, _), do: {:noreply, socket}

  defp write(socket, action, data) do
    scope = socket.assigns.current_scope

    {:noreply,
     socket
     |> assign(busy: true, error: nil)
     |> start_async({:write, action}, fn -> ProjectFlow.write(action, data, scope) end)}
  end

  @impl true
  def handle_async({:write, action}, {:ok, {:ok, result}}, socket) do
    socket = assign(socket, :busy, false)

    case action do
      "human_review" ->
        socket = socket |> assign(:review_form, nil) |> put_flash(:info, "Review decision saved")

        if result["followup_campaign"] do
          {:noreply, push_navigate(socket, to: ~p"/campaigns/#{result["followup_campaign"]}")}
        else
          {:noreply, load(socket)}
        end

      "project" ->
        {:noreply, push_navigate(socket, to: ~p"/projects/#{result["project"]}")}

      "campaign" ->
        socket =
          if result["start_error"],
            do: put_flash(socket, :error, result["start_error"]),
            else: socket

        {:noreply, push_navigate(socket, to: ~p"/campaigns/#{result["campaign"]}")}

      _ ->
        {:noreply, load(socket)}
    end
  end

  def handle_async({:write, _}, {:ok, {:error, reason}}, socket),
    do: {:noreply, socket |> assign(busy: false, error: reason) |> load()}

  def handle_async({:write, _}, {:exit, _}, socket),
    do:
      {:noreply,
       assign(socket,
         busy: false,
         error: "The request failed. Check the recorded status before retrying."
       )}

  defp load(socket) do
    params = socket.assigns.params
    campaign = if params["name"], do: ProjectFlow.campaign(params["name"])
    project_name = params["project"] || (campaign && campaign.project)
    project = if project_name, do: ProjectFlow.project(project_name)
    orders = if campaign, do: ProjectFlow.orders(campaign), else: []
    order = Enum.find(orders, &(params["order"] in Map.get(&1, :aliases, [&1.id])))
    run = if campaign, do: CampaignAutomation.latest(campaign.name)
    domain = if campaign, do: ProjectFlow.domain(campaign.id)

    pending_pairs =
      if domain, do: Judgement.list_pending(domain: domain.name, limit: 10_000), else: []

    needed_pairs = Enum.filter(pending_pairs, &ProjectFlow.priority_needed?(&1, orders))
    pair = if !order, do: List.first(needed_pairs)

    priority =
      ProjectFlow.priority_progress(domain)
      |> Map.put(:pending, length(needed_pairs))
      |> Map.put(:retained, length(pending_pairs) - length(needed_pairs))

    events = if order, do: ProjectFlow.trajectory(campaign, order), else: []

    unity_jobs =
      if project && project.name == "unity-explorer",
        do: ProjectFlow.unity_jobs(order, campaign),
        else: []

    unity_job = Enum.find(unity_jobs, &(to_string(&1.id) == params["unity_job"]))

    review_form =
      if socket.assigns.review_form == nil ||
           (socket.assigns.order && socket.assigns.order.id) != (order && order.id) do
        review = order && Map.get(order, :review)

        to_form(
          %{
            "decision" => "note",
            "notes" => "",
            "evidence" => "",
            "owner_url" => "",
            "expected_review_id" => to_string((review && review.id) || 0)
          },
          as: :review
        )
      else
        socket.assigns.review_form
      end

    socket
    |> assign(
      agent_log_count: Enum.count(events, &String.starts_with?(&1.id, ["agent-", "activity-"])),
      review_form: review_form,
      active_count: Enum.count(orders, &(ProjectFlow.work_group(&1) == :active)),
      review_count: Enum.count(orders, &(ProjectFlow.work_group(&1) == :review)),
      complete_count: Enum.count(orders, &(ProjectFlow.work_group(&1) == :complete)),
      project: project,
      unity_job: unity_job,
      unity_job_count: length(unity_jobs),
      campaign: campaign,
      order: order,
      candidate:
        if(order && Map.get(order, :branch),
          do: TournamentUi.FixBranches.get_branch(order.branch.id)
        ),
      run: run,
      pair: pair,
      priority: priority,
      can_judge: campaign && ProjectFlow.allowed?(campaign, socket.assigns.current_scope),
      order_count: length(orders),
      title:
        cond do
          order -> order.payload["title"]
          campaign -> "Campaign console"
          project -> project.name
          true -> "Projects"
        end
    )
    |> refresh_stream(:projects, ProjectFlow.projects())
    |> refresh_stream(:sources, if(project, do: ProjectFlow.sources(project.id), else: []))
    |> refresh_stream(:campaigns, if(project, do: ProjectFlow.campaigns(project.id), else: []))
    |> refresh_stream(
      :active_orders,
      Enum.filter(orders, &(ProjectFlow.work_group(&1) == :active))
    )
    |> refresh_stream(
      :review_orders,
      Enum.filter(orders, &(ProjectFlow.work_group(&1) == :review))
    )
    |> refresh_stream(
      :complete_orders,
      Enum.filter(orders, &(ProjectFlow.work_group(&1) == :complete))
    )
    |> refresh_stream(:orders, orders)
    |> refresh_stream(
      :source_evidence,
      if(order, do: TournamentUi.SourceEvidence.for_order(campaign, order), else: [])
    )
    |> refresh_stream(:events, Enum.reject(events, &String.starts_with?(&1.id, "agent-")))
    |> refresh_stream(:agent_logs, Enum.filter(events, &String.starts_with?(&1.id, "agent-")))
    |> refresh_stream(
      :agent_turns,
      TournamentUi.AgentLog.groups(Enum.filter(events, &String.starts_with?(&1.id, "agent-")))
    )
    |> refresh_stream(:agents, ProjectFlow.campaign_agents(campaign))
    |> refresh_stream(:unity_jobs, unity_jobs)
    |> refresh_stream(
      :unity_workers,
      if(project && project.name == "unity-explorer", do: ProjectFlow.unity_workers(), else: [])
    )
  end

  defp source_picker(socket, data) do
    kind = data["kind"] || "repository"
    entries = Enum.filter(socket.assigns.source_catalog["entries"], &(&1["kind"] == kind))
    providers = entries |> Enum.map(& &1["provider"]) |> Enum.uniq() |> Enum.sort()
    provider = if data["provider"] in providers, do: data["provider"], else: ""
    query = String.downcase(data["q"] || "")

    entries =
      Enum.filter(entries, fn entry ->
        (provider == "" || entry["provider"] == provider) &&
          String.contains?(String.downcase(entry["name"] <> " " <> entry["locator"]), query)
      end)

    selected = Enum.find(entries, &(&1["id"] == data["catalog_id"]))

    data =
      Map.merge(data, %{
        "kind" => kind,
        "provider" => provider,
        "catalog_id" => (selected && selected["id"]) || ""
      })

    assign(socket,
      picker_form: to_form(data, as: :source),
      provider_options: [{"All connections", ""} | Enum.map(providers, &{&1, &1})],
      source_options: [{"Select a source", ""} | Enum.map(entries, &{&1["name"], &1["id"]})],
      selected_source: selected
    )
  end

  defp refresh_stream(socket, name, items) do
    cache = socket.assigns[:stream_cache] || %{}
    previous = Map.get(cache, name)
    socket = assign(socket, :stream_cache, Map.put(cache, name, items))

    if is_nil(previous) or Enum.map(previous, & &1.id) != Enum.map(items, & &1.id) do
      stream(socket, name, items, reset: true)
    else
      old = Map.new(previous, &{&1.id, &1})
      current = Map.new(items, &{&1.id, &1})

      socket =
        Enum.reduce(previous, socket, fn item, acc ->
          if Map.has_key?(current, item.id), do: acc, else: stream_delete(acc, name, item)
        end)

      Enum.reduce(items, socket, fn item, acc ->
        if old[item.id] == item, do: acc, else: stream_insert(acc, name, item)
      end)
    end
  end

  defp label("waiting_human"), do: "Judging priority"
  defp label("ready_for_approval"), do: "Execution batch finished · review outcomes"
  defp label("validating"), do: "Agent execution and checks"
  defp label("validated"), do: "Candidate checked · review required"
  defp label("authored"), do: "Code candidate · verification pending"
  defp label("complete"), do: "Completed"
  defp label(nil), do: "Not started"
  defp label(value), do: String.replace(value, "_", " ")
  defp verdict_label("a-wins"), do: "A first"
  defp verdict_label("a-wins-big"), do: "A much more urgent"
  defp verdict_label("b-wins"), do: "B first"
  defp verdict_label("b-wins-big"), do: "B much more urgent"
  defp verdict_label("tie"), do: "Equal priority"
  defp verdict_label(value), do: String.replace(value, "-", " ")

  defp source_body(source) do
    content = source.config["content"] || ""

    case Jason.decode(content) do
      {:ok, %{"body" => body}} when is_binary(body) -> body
      _ -> content
    end
  end

  @impl true
  def render(assigns) do
    ~H"""
    <.workspace_page current={:projects} flash={@flash} title={@title}>
      <:title_actions>
        <.link :if={@project} navigate={~p"/projects/#{@project.name}"}>{@project.name}</.link>
        <.link :if={@order} navigate={~p"/campaigns/#{@campaign.name}"}>{@campaign.name}</.link>
      </:title_actions>
      <p :if={@error} role="alert" id="flow-error" class="error">{@error}</p>
      <p :if={@busy} role="status">Saving…</p>
      <%= cond do %>
        <% @live_action == :projects -> %>
          <.form for={@project_form} phx-submit="project" id="new-project" class="panel grid gap-4">
            <.input field={@project_form[:name]} label="Project name" required />
            <.input field={@project_form[:description]} type="textarea" label="Goal" required />
            <button disabled={@busy}>Create project</button>
          </.form>
          <div id="projects" phx-update="stream" class="stack">
            <p id="projects-empty" class="hidden only:block">No projects yet.</p>
            <.link
              :for={{id, project} <- @streams.projects}
              id={id}
              navigate={~p"/projects/#{project.name}"}
              class="panel block"
            >
              <strong>{project.name}</strong>
              <p>{project.description}</p>
            </.link>
          </div>
        <% @live_action == :project && @project -> %>
          <p class="project-description">{@project.description}</p>
          <nav class="section-tabs" aria-label="Project sections">
            <a href="#project-campaigns">Campaigns</a>
            <a href="#project-sources">Sources</a>
            <a :if={@project.name == "unity-explorer"} href="#unity-worker-pool">Workers</a>
          </nav>
          <section id="project-campaigns" class="project-campaigns">
            <h2>Campaigns</h2>
            <p class="section-intro">
              Follow active work or start a campaign from this project’s sources.
            </p>
            <div id="campaigns" phx-update="stream" class="stack">
              <.link
                :for={{id, campaign} <- @streams.campaigns}
                id={id}
                navigate={~p"/campaigns/#{campaign.name}"}
                class="project-campaign-card"
              >
                <strong>{campaign.name}</strong>
                <span class="status-pill" data-status={campaign.run_status || campaign.status}>
                  {label(campaign.run_status || campaign.status)}
                </span>
                <p>{campaign.objective}</p>
                <span class="campaign-open">Open campaign →</span>
              </.link>
            </div>
            <div id="start-campaign" class="panel campaign-create">
              <h3>Start a campaign</h3>
              <.form for={@campaign_form} phx-submit="campaign" id="new-campaign" class="grid gap-3">
                <.input field={@campaign_form[:name]} label="Campaign name" required />
                <.input
                  field={@campaign_form[:objective]}
                  type="textarea"
                  label="What should improve?"
                  required
                />
                <button disabled={@busy}>Start campaign</button>
              </.form>
            </div>
          </section>
          <section :if={@project.name == "unity-explorer"} id="unity-worker-pool" class="panel mt-6">
            <h2>Unity workers</h2>
            <p class="section-intro">
              Native Unity checks · one job per host · readiness refreshed every two minutes
            </p>
            <div id="unity-workers" phx-update="stream" class="stack">
              <p id="unity-workers-empty" class="hidden only:block">Waiting for worker discovery.</p>
              <article
                :for={{id, worker} <- @streams.unity_workers}
                id={id}
                class="project-campaign-card"
              >
                <strong>{worker.id}</strong><span class="status-pill">{worker.status}</span>
                <p>{worker.platform} · Unity {worker.version || "unknown"}</p>
                <p>{Enum.join(worker.blockers, " · ")}</p>
                <p class="muted">Last checked: {worker.collected_at}</p>
              </article>
            </div>
          </section>
          <section id="project-sources" class="panel project-sources">
            <h2>Project sources</h2>
            <p class="section-intro">
              Select a source to read its evidence. Add repositories, issues, skills, or feedback below.
            </p>
            <div class="source-browser">
              <div id="sources" phx-update="stream" class="source-list">
                <p id="sources-empty" class="hidden only:block">
                  No sources yet. Add your first source below.
                </p>
                <article :for={{id, source} <- @streams.sources} id={id} class="source-row">
                  <button type="button" phx-click="inspect_source" phx-value-id={source.id}>
                    <span class="source-kind">{source.kind}</span>
                    <h3>{source.name}</h3>
                    <span class="source-read">Read source →</span>
                  </button>
                </article>
              </div>
              <div id="attached-source-preview" class="attached-source-preview">
                <%= if @attached_source do %>
                  <span class="source-kind">{@attached_source.kind}</span>
                  <h3>{@attached_source.name}</h3>
                  <a
                    :if={SafeMarkdown.safe_link?(@attached_source.locator)}
                    href={@attached_source.locator}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    Open original source ↗
                  </a>
                  <div class="work-order-content">
                    {SafeMarkdown.render(source_body(@attached_source))}
                  </div>
                <% else %>
                  <div class="source-placeholder">
                    <span aria-hidden="true">↖</span>
                    <h3>Explore your sources</h3>
                    <p>Choose an item to see its full content here.</p>
                  </div>
                <% end %>
              </div>
            </div>
            <div class="source-add">
              <h3>Add source material</h3>
              <div class="source-mode-switch">
                <button
                  type="button"
                  phx-click="source_mode"
                  phx-value-mode="catalog"
                  id="choose-source"
                  aria-pressed={@source_mode == "catalog"}
                >
                  Choose from Lore / Umbrella
                </button>
                <button
                  type="button"
                  phx-click="source_mode"
                  phx-value-mode="text"
                  id="write-feedback"
                  aria-pressed={@source_mode == "text"}
                >
                  Write feedback
                </button>
              </div>
              <%= if @source_mode == "catalog" do %>
                <.form
                  for={@picker_form}
                  phx-change="source_picker"
                  phx-submit="source"
                  id="source-picker"
                  class="source-picker-grid"
                >
                  <.input
                    field={@picker_form[:kind]}
                    type="select"
                    label="Source type"
                    options={[
                      {"Repositories", "repository"},
                      {"Bugs", "bugs"},
                      {"Issues", "issues"},
                      {"Skills", "skill"},
                      {"Planning", "planning"},
                      {"User feedback", "feedback"},
                      {"Environment", "environment"},
                      {"Agent instructions", "agent"}
                    ]}
                  />
                  <.input
                    field={@picker_form[:provider]}
                    type="select"
                    label="Connection"
                    options={@provider_options}
                  />
                  <.input field={@picker_form[:q]} label="Find a source" phx-debounce="200" />
                  <.input
                    field={@picker_form[:catalog_id]}
                    type="select"
                    label="Source"
                    options={@source_options}
                    required
                  />
                  <article :if={@selected_source} id="source-preview" class="panel">
                    <strong>{@selected_source["name"]}</strong>
                    <p>{@selected_source["locator"]}</p>
                    <pre>{@selected_source["content"]}</pre>
                    <p :if={@selected_source["truncated"]} class="muted">
                      Preview and saved excerpt limited to 18,000 characters.
                    </p>
                  </article>
                  <button disabled={@busy || !@selected_source}>Add selected source</button>
                </.form>
                <p class="muted mt-3">
                  Catalog collected: {@source_catalog["collected_at"] || "not yet available"}
                </p>
                <p :if={@source_catalog["errors"] != []} role="status">
                  {Enum.join(@source_catalog["errors"], "; ")}
                </p>
                <button type="button" phx-click="reload_sources" class="mt-2">Reload sources</button>
              <% else %>
                <.form for={@source_form} phx-submit="source" id="new-source" class="grid gap-3 mt-6">
                  <input type="hidden" name="source[kind]" value="feedback" />
                  <.input field={@source_form[:name]} label="Title" required />
                  <.input field={@source_form[:content]} type="textarea" label="Feedback" required />
                  <button disabled={@busy}>Add feedback</button>
                </.form>
              <% end %>
            </div>
          </section>
        <% @campaign && !@order && @live_action != :order -> %>
          <section id="campaign-state" class="panel campaign-summary">
            <div class="campaign-introduction">
              <p class="eyebrow">Campaign · {@order_count} work orders</p>
              <h2>{@campaign.name}</h2>
              <p>{@campaign.objective}</p>
            </div>
            <strong class="status-pill" data-status={@run && @run.status}>
              <%= cond do %>
                <% @campaign.status == "closed" -> %>
                  Historical campaign
                <% @active_count > 0 -> %>
                  Work in progress
                <% @review_count > 0 -> %>
                  Implementation and review remain
                <% true -> %>
                  {label(@run && @run.status)}
              <% end %>
            </strong>
            <p :if={@run && @run.last_error != ""} class="error">{@run.last_error}</p>
            <button :if={!@run && @campaign.status == "active"} phx-click="start" disabled={@busy}>
              Start generation
            </button>
            <button :if={@run && @run.status == "blocked"} phx-click="retry" disabled={@busy}>
              Retry
            </button>
            <div id="agents" phx-update="stream" class="mt-3">
              <p id="agents-empty" class="hidden only:block">No active execution reported.</p>
              <p :for={{id, agent} <- @streams.agents} id={id}>
                {agent.actor} · last heartbeat {agent.heartbeat}
              </p>
            </div>
          </section>
          <nav class="section-tabs" aria-label="Campaign sections">
            <a href="#running-now">Running <span>{@active_count}</span></a>
            <a href="#human-review-queue">Review <span>{@review_count}</span></a>
            <a href="#priority">Priority <span>{@priority.pending}</span></a>
            <a href="#priority-queue">Work orders <span>{@order_count}</span></a>
          </nav>
          <div class="grid gap-5 mt-6 lg:grid-cols-2">
            <section id="running-now" class="panel min-w-0">
              <h2>Running now <span class="status-pill">{@active_count}</span></h2>
              <p>
                Live activity refreshes every three seconds. Open a work order for its full trajectory.
              </p>
              <div id="active-orders" phx-update="stream" class="stack mt-4">
                <p id="active-orders-empty" class="hidden only:block">No work order is executing.</p>
                <article
                  :for={{id, item} <- @streams.active_orders}
                  id={id}
                  class="border-t pt-4 min-w-0"
                >
                  <.link navigate={~p"/campaigns/#{@campaign.name}/work-orders/#{item.id}"}>
                    <h3>{item.payload["title"]}</h3>
                  </.link>
                  <p class="status-pill" data-status={item.status}>{label(item.status)}</p>
                  <p :if={Map.get(item, :dispatch)}>
                    Supervisor · started {item.dispatch.created_at} UTC · {div(
                      max(item.dispatch.elapsed_seconds, 0),
                      60
                    )} min elapsed
                  </p>
                  <p :if={Map.get(item, :worker)}>
                    {item.worker.actor} · heartbeat {item.worker.heartbeat} UTC
                  </p>
                  <p :if={Map.get(item, :activity)}>Last output {item.activity.at} UTC</p>
                  <pre
                    :if={Map.get(item, :activity)}
                    class="max-h-40 overflow-auto whitespace-pre-wrap text-sm"
                  >{item.activity.body}</pre>
                </article>
              </div>
            </section>
            <section id="human-review-queue" class="panel min-w-0">
              <h2>Needs attention <span class="status-pill">{@review_count}</span></h2>
              <div id="review-orders" phx-update="stream" class="stack mt-4">
                <p id="review-orders-empty" class="hidden only:block">Nothing awaiting review.</p>
                <article :for={{id, item} <- @streams.review_orders} id={id} class="border-t pt-4">
                  <.link navigate={~p"/campaigns/#{@campaign.name}/work-orders/#{item.id}"}>
                    <h3>{item.payload["title"]}</h3>
                  </.link>
                  <p>{label(item.status)}</p>
                  <p :if={Map.get(item, :outcome)} class="break-words">{item.outcome.message}</p>
                  <p :if={Map.get(item, :outcome)}>{item.outcome.next}</p>
                  <.link navigate={~p"/campaigns/#{@campaign.name}/work-orders/#{item.id}"}>
                    Open work order →
                  </.link>
                </article>
              </div>
            </section>
          </div>
          <section id="completed-work" class="panel mt-6">
            <h2>Closed and handed off <span class="status-pill">{@complete_count}</span></h2>
            <div id="complete-orders" phx-update="stream" class="stack">
              <p id="complete-orders-empty" class="hidden only:block">
                No completed work or resolved handoffs yet.
              </p>
              <.link
                :for={{id, item} <- @streams.complete_orders}
                id={id}
                navigate={~p"/campaigns/#{@campaign.name}/work-orders/#{item.id}"}
              >
                {item.payload["title"]} · {label(item.status)}
              </.link>
            </div>
          </section>
          <section id="priority" class="panel priority-panel mt-6">
            <h2>Set priority</h2>
            <p>
              Compare two work orders. Choose which should be worked on first; results update the priority queue.
            </p>
            <p id="priority-progress" class="priority-progress">
              {@priority.done} comparisons completed · {@priority.pending} waiting · {@order_count} work orders
            </p>
            <p :if={!@can_judge} id="priority-permission">
              Sign in again to judge priority and manage this campaign.
            </p>
            <p :if={!@pair} id="priority-empty">
              <%= cond do %>
                <% @priority.retained > 0 && @priority.pending == 0 -> %>
                  Priority is already set for the selected work. Your previous judgments are preserved; execution attempts do not need another priority vote.
                <% @run && @run.status == "blocked" -> %>
                  Priority comparisons are unavailable while this run is blocked. Resolve the error above and retry.
                <% @order_count < 2 -> %>
                  Waiting for at least two generated work orders to compare.
                <% @priority.done > 0 -> %>
                  All available comparisons are complete. Current priorities appear below; more comparisons may arrive in the next round.
                <% true -> %>
                  Waiting for the tournament to prepare comparisons from these work orders.
              <% end %>
            </p>
            <div :if={@pair} id="priority-comparison" class="mt-4">
              <h3>Which should happen first?</h3>
              <div class="comparison-grid">
                <article :for={side <- ~w(a b)} class={"comparison-card side-#{side}"}>
                  <div class="comparison-heading">
                    <span class="side-label">{String.upcase(side)}</span>
                    <h3>{@pair.trace_payload["card_#{side}"]["title"]}</h3>
                  </div>
                  <button
                    :if={(side <> "-wins") in (@pair.output_definition["verdict_enum"] || [])}
                    id={"prioritize-#{side}"}
                    class="choose-order"
                    phx-click="judge"
                    phx-value-verdict={side <> "-wins"}
                    phx-value-pair={@pair.id}
                    disabled={@busy || !@can_judge}
                    phx-disable-with="Saving…"
                  >
                    Work on {String.upcase(side)} first <span aria-hidden="true">→</span>
                  </button>
                  <div class="work-order-content">
                    {SafeMarkdown.render(@pair.trace_payload["card_#{side}"]["body"])}
                  </div>
                </article>
              </div>
              <div class="vote-options">
                <button
                  :for={
                    verdict <-
                      Enum.reject(
                        @pair.output_definition["verdict_enum"] || [],
                        &(&1 in ["a-wins", "b-wins"])
                      )
                  }
                  class={
                    if verdict in ["discard-a", "discard-b", "skip"],
                      do: "secondary",
                      else: "alternate-vote"
                  }
                  phx-click="judge"
                  phx-value-verdict={verdict}
                  phx-value-pair={@pair.id}
                  disabled={@busy || !@can_judge}
                  phx-disable-with="Saving…"
                >
                  {verdict_label(verdict)}
                </button>
              </div>
            </div>
          </section>
          <section class="mt-6" id="priority-queue">
            <h2>Priority queue</h2>
            <p>Ranked work orders appear first. Unranked work orders await comparisons.</p>
            <div id="orders" phx-update="stream" class="stack">
              <p id="orders-empty" class="hidden only:block">Waiting for generated work orders.</p>
              <.link
                :for={{id, order} <- @streams.orders}
                id={id}
                navigate={~p"/campaigns/#{@campaign.name}/work-orders/#{order.id}"}
                class="panel queue-card block"
              >
                <h3>{order.payload["title"]}</h3>
                <p :if={Map.get(order, :rank)}>
                  Priority #{order.rank.rank} · {order.rank.points} points · {order.rank.played} comparisons
                </p>
                <p>{label(order.status)}</p>
              </.link>
            </div>
          </section>
        <% @order -> %>
          <div class="order-heading-meta">
            <span id="work-order-state" class="status-pill" data-status={@order.status}>
              {label(@order.status)}
            </span>
            <a href="#source-evidence">Source evidence</a>
            <a href="#work-order-plan">Plan</a>
            <a href="#agent-trajectory">Execution &amp; logs</a>
            <span :if={length(Map.get(@order, :attempts, [])) > 1} id="work-order-history-note">
              Previous plans and execution attempts are retained in this work order’s history. Priority is unchanged.
            </span>
          </div>
          <section
            id="work-order-workflow"
            class="panel workflow-strip"
            aria-label="Work order progress"
          >
            <a href="#work-order-plan">
              <span class="step-number">1</span><span>Plan<strong>Defined</strong></span>
            </a>
            <a href="#agent-trajectory">
              <span class="step-number">2</span><span>Agent<strong>{label(@order.status)}</strong></span>
            </a>
            <div>
              <span class="step-number">3</span><span>Unity checks<strong>{if @unity_job_count > 0, do: "#{@unity_job_count} recorded", else: "Not recorded"}</strong></span>
            </div>
            <div>
              <span class="step-number">4</span><span>Pull request<strong>{if Map.get(@order, :pr), do: label(@order.pr.state), else: "Not created"}</strong></span>
            </div>
          </section>
          <div class="order-layout">
            <div class="order-main">
              <section :if={Map.get(@order, :dispatch)} id="work-order-execution" class="panel mb-6">
                <h2>Execution</h2>
                <p>Dispatch #{@order.dispatch.id} · recorded {@order.dispatch.created_at} UTC</p>
                <p :if={@order.dispatch.branch_name != ""}>Branch {@order.dispatch.branch_name}</p>
                <div :if={Map.get(@order, :outcome)} id="execution-outcome">
                  <h3>{@order.outcome.title}</h3>
                  <p>{@order.outcome.message}</p>
                  <p id="execution-next-step">{@order.outcome.next}</p>
                  <a href="#agent-logs">Read agent logs</a>
                  <details :if={@order.outcome.kind == :turn_limit} id="execution-evidence">
                    <summary>Verified stop reason</summary>
                    <pre>Iteration budget reached ({@order.outcome.turn_limit}/{@order.outcome.turn_limit}) — response may be incomplete</pre>
                    <p class="break-all">Transcript SHA-256: {@order.outcome.log_digest}</p>
                  </details>
                </div>
                <p :if={!Map.get(@order, :outcome)}>{@order.dispatch.detail}</p>
                <details :if={Map.get(@order, :outcome)} id="legacy-execution-error">
                  <summary>Original harness error · historical record</summary>
                  <p>{@order.dispatch.detail}</p>
                </details>
                <p :if={Map.get(@order, :worker)}>
                  {@order.worker.actor} · heartbeat {@order.worker.heartbeat} UTC
                </p>
                <p :if={Map.get(@order, :activity)}>Last agent output {@order.activity.at} UTC</p>
                <p :if={@order.status == "Waiting for agent heartbeat"} class="error">
                  No live worker heartbeat. This claim may be stalled.
                </p>
              </section>
              <section id="work-order-plan" class="panel">
                <h2>Plan</h2>
                <div class="work-order-content order-document">
                  {SafeMarkdown.render(@order.payload["body"])}
                </div>
              </section>
              <section id="agent-trajectory" class="mb-6">
                <h2>Progress and results</h2>
                <p :if={@agent_log_count == 0} id="agent-logs-empty" class="panel">
                  No agent output has been recorded for this work order.
                  <span :if={
                    @order.status == "Needs human attention" && @order.dispatch.branch_name == ""
                  }>
                    It was routed to human review without starting a coding agent.
                  </span>
                </p>
                <p :if={@agent_log_count > 0}>
                  Updates live · older attempts without turn markers are grouped by tool step
                </p>
                <ol id="trajectory" phx-update="stream" class="stack border-l pl-5 mt-6">
                  <li id="trajectory-empty" class="hidden only:block">No activity recorded yet.</li>
                  <li :for={{id, event} <- @streams.events} id={id} class="panel min-w-0">
                    <h3>
                      <a href={"#" <> id}>{event.title}</a>
                      <span :if={event.result}>{event.result}</span>
                    </h3>
                    <p class="whitespace-pre-wrap break-words">
                      {String.slice(event.body || "", 0, 500)}
                    </p>
                    <details :if={String.length(event.body || "") > 500} id={"full-" <> id}>
                      <summary>Read full entry</summary>
                      <pre class="whitespace-pre-wrap break-words overflow-x-auto">{event.body}</pre>
                    </details>
                  </li>
                </ol>
                <div id="agent-turns" phx-update="stream" class="stack mt-4">
                  <article :for={{id, turn} <- @streams.agent_turns} id={id} class="panel min-w-0">
                    <details :if={turn.setup} id={"setup-" <> id}>
                      <summary>
                        {turn.title}<span :if={turn.attempt > 0}> · Attempt {turn.attempt}</span>
                      </summary>
                      <pre class="terminal-output whitespace-pre-wrap break-words">{TournamentUi.TerminalOutput.render(turn.segments)}</pre>
                    </details>
                    <div :if={!turn.setup}>
                      <h3>
                        <a href={"#" <> id}>{turn.title}</a><span :if={turn.attempt > 0}> · Attempt {turn.attempt}</span>
                      </h3>
                      <pre class="terminal-output whitespace-pre-wrap break-words">{TournamentUi.TerminalOutput.render(turn.segments, 1500)}</pre>
                      <details :if={String.length(turn.body) > 1500} id={"full-" <> id}>
                        <summary>Full turn output</summary>
                        <pre class="terminal-output whitespace-pre-wrap break-words">{TournamentUi.TerminalOutput.render(turn.segments)}</pre>
                      </details>
                    </div>
                  </article>
                </div>
                <details :if={@agent_log_count > 0} id="agent-logs" class="panel mt-4">
                  <summary>Raw transcript · {@agent_log_count} fragments</summary>
                  <div
                    id="agent-log-entries"
                    phx-update="stream"
                    class="max-h-[32rem] overflow-auto mt-4"
                  >
                    <article :for={{id, event} <- @streams.agent_logs} id={id} class="py-2 border-b">
                      <a href={"#" <> id} class="text-sm">
                        {TournamentUi.AgentLog.title(event.body)} · {event.recorded_at} UTC
                      </a>
                      <pre class="whitespace-pre-wrap break-words">{TournamentUi.AgentLog.clean(event.body)}</pre>
                      <details id={"raw-" <> id}>
                        <summary>Raw entry</summary>
                        <pre class="whitespace-pre-wrap break-words">{event.body}</pre>
                      </details>
                    </article>
                  </div>
                </details>
              </section>
            </div>
            <aside class="order-sidebar" aria-label="Work order context and actions">
              <section class="panel" id="agent-status-card">
                <h2>Agent status</h2>
                <span class="status-pill" data-status={@order.status}>{label(@order.status)}</span>
                <p :if={Map.get(@order, :worker)} class="context-line">{@order.worker.actor}</p>
                <p :if={Map.get(@order, :activity)} class="muted">
                  Last output {@order.activity.at} UTC
                </p>
                <a class="text-action" href="#agent-trajectory">Open execution →</a>
              </section>
              <section
                :if={Map.get(@order, :execution) && Map.get(@order, :outcome)}
                id="lane-execution-outcome"
                class="panel mb-6"
              >
                <h2>{@order.outcome.title}</h2>
                <p>{@order.outcome.message}</p>
                <p>{@order.outcome.next}</p>
                <div :if={Map.get(@order.outcome, :report)} id="investigation-findings" class="mt-4">
                  <p><strong>Owning repository:</strong> {@order.outcome.report["owner"]}</p>
                  <p>{String.slice(@order.outcome.report["summary"], 0, 600)}</p>
                  <details id="investigation-evidence">
                    <summary>Findings, checks and remaining work</summary>
                    <p>{@order.outcome.report["summary"]}</p>
                    <h3>Still needed</h3>
                    <ul>
                      <li :for={item <- @order.outcome.report["unresolved"]}>{item}</li>
                    </ul>
                    <h3>Checks recorded by the agent</h3>
                    <ul>
                      <li :for={item <- @order.outcome.report["checks"] || []}>{item}</li>
                    </ul>
                  </details>
                </div>
                <a href="#agent-trajectory">Review agent activity</a>
                <details id="lane-stop-evidence">
                  <summary>Recorded stop reason</summary>
                  <p>{@order.execution.detail}</p>
                </details>
              </section>
              <section
                :if={
                  Map.get(@order, :dispatch) &&
                    @order.dispatch.outcome in ["routed-to-human", "failed"] &&
                    (!@order.review || @order.review.decision == "note")
                }
                id="human-review"
                class="panel mb-6"
              >
                <h2>What you can do next</h2>
                <p
                  :if={String.starts_with?(@order.dispatch.detail || "", "work_type ")}
                  id="handoff-reason"
                >
                  This work order was automatically routed by its work type. No agent investigation
                  was performed by this dispatch. Inspect the source evidence, reproduce the problem,
                  and identify the owning repository before choosing the next step.
                </p>
                <a href={"#events-dispatch-#{@order.dispatch.id}"}>
                  Read the recorded handoff reason
                </a>
                <p>
                  Record findings or decide the next step. Closing this review does not close the upstream issue or mark code as verified.
                </p>
                <.form
                  for={@review_form}
                  id="human-review-form"
                  phx-change="review_change"
                  phx-submit="human_review"
                >
                  <.input field={@review_form[:expected_review_id]} type="hidden" label="" />
                  <.input
                    field={@review_form[:decision]}
                    type="select"
                    label="Next step"
                    options={[
                      {"Save findings — keep in review", "note"},
                      {"Create clarified follow-up campaign", "followup"},
                      {"Hand off to owning repository", "route"},
                      {"Close this review with evidence", "close"}
                    ]}
                  />
                  <.input
                    field={@review_form[:notes]}
                    type="textarea"
                    label="Findings and next steps"
                    required
                  />
                  <.input
                    field={@review_form[:evidence]}
                    type="textarea"
                    label="Evidence: reproduction, checks, or issue links"
                  />
                  <.input
                    :if={@review_form[:decision].value == "route"}
                    field={@review_form[:owner_url]}
                    type="url"
                    label="Owning repository or ticket URL"
                    required
                  />
                  <p>
                    A follow-up preserves this work order and its sources. Review the new campaign, then start generation.
                  </p>
                  <button
                    id="save-human-review"
                    disabled={@busy || !@can_judge}
                    phx-disable-with="Saving…"
                  >
                    Save decision
                  </button>
                </.form>
              </section>
              <section :if={Map.get(@order, :review)} id="latest-review" class="panel mb-6">
                <h2>Latest review decision</h2>
                <p>{@order.review.decision} · {@order.review.notes}</p>
                <p>{@order.review.evidence}</p>
                <a :if={@order.review.owner_url != ""} href={@order.review.owner_url}>
                  Owning repository or ticket
                </a>
                <.link
                  :if={@order.review.followup}
                  navigate={~p"/campaigns/#{@order.review.followup}"}
                >
                  Open follow-up campaign
                </.link>
              </section>
              <section id="source-evidence" class="panel mb-6">
                <h2>Source evidence</h2>
                <div id="source-evidence-list" phx-update="stream" class="stack">
                  <p id="source-evidence-empty" class="hidden only:block">
                    No linked source evidence is recorded for this work order.
                  </p>
                  <article
                    :for={{id, evidence} <- @streams.source_evidence}
                    id={id}
                    class="border-t pt-4"
                  >
                    <h3>{evidence.title}</h3>
                    <p>{evidence.kind}</p>
                    <p>Collected: {evidence.collected_at || "not recorded"}</p>
                    <p :if={evidence.state}>Issue status when collected: {evidence.state}</p>
                    <p :if={evidence.created_at}>Reported: {evidence.created_at}</p>
                    <p :if={evidence.updated_at}>Source updated: {evidence.updated_at}</p>
                    <p :if={evidence.labels != []}>{Enum.join(evidence.labels, " · ")}</p>
                    <ul class="my-3">
                      <li :for={link <- evidence.links}>
                        <a href={link.url} class="break-all">{link.label}</a>
                      </li>
                    </ul>
                    <div class="work-order-content source-report-body">
                      {SafeMarkdown.render(evidence.body)}
                    </div>
                  </article>
                </div>
              </section>
              <section :if={@candidate} id="code-candidate" class="panel mt-6">
                <h2>Code candidate</h2>
                <p class="break-all">Commit {@candidate.head_sha}</p>
                <p>
                  Compiler checks do not establish a verified fix. Review the change and behavioral regression evidence before publishing.
                </p>
                <details id="candidate-diff">
                  <summary>Read code diff</summary>
                  <pre
                    :if={@candidate.diff && @candidate.diff != ""}
                    class="whitespace-pre-wrap break-words max-h-[32rem] overflow-auto"
                  >{@candidate.diff}</pre>
                  <p :if={!@candidate.diff || @candidate.diff == ""}>
                    The recorded patch could not be loaded. This is missing evidence, not an empty change.
                  </p>
                </details>
              </section>
              <section :if={Map.get(@order, :pr)} class="panel mt-6" id="pull-request">
                <a :if={@order.pr.state == "complete"} href={@order.pr.url}>Open pull request</a>
                <p :if={@order.pr.state != "complete"}>Pull request: {@order.pr.state}</p>
                <p :if={@order.pr.error != ""} class="error">{@order.pr.error}</p>
              </section>
              <button
                :if={
                  Map.get(@order, :branch) && @order.branch.status == "validated" &&
                    (!Map.get(@order, :pr) || @order.pr.state == "blocked")
                }
                phx-click="pull_request"
                disabled={@busy}
                class="mt-6"
              >
                Create pull request
              </button>
            </aside>
          </div>
        <% true -> %>
          <p id="not-found">Not found.</p>
      <% end %>
      <section
        :if={@project && @project.name == "unity-explorer"}
        id="unity-native-jobs"
        class="panel mt-6"
      >
        <h2>Unity compiler checks</h2>
        <div id="unity-job-list" phx-update="stream" class="stack">
          <p id="unity-jobs-empty" class="hidden only:block">No Unity checks queued.</p>
          <article :for={{id, job} <- @streams.unity_jobs} id={id} class="project-campaign-card">
            <.link navigate={~p"/projects/#{@project.name}?#{[unity_job: job.id]}"}>
              Check #{job.id}
            </.link>
            <span class="status-pill">{job.state}</span>
            <p>
              {job.worker_id || job.platform} · {String.slice(job.head_sha, 0, 12)} · {job.branch_name}
            </p>
            <p :if={job.state == "queued"}>Waiting · {job.ahead} earlier check(s) on this platform</p>
            <p :if={job.started_at}>Started {job.started_at} UTC</p>
            <p :if={job.finished_at}>Finished {job.finished_at} UTC</p>
            <p :if={job.error != ""} class="error">{job.error}</p>
          </article>
        </div>
        <article :if={@unity_job} id="unity-job-log" class="mt-4">
          <h3>Check #{@unity_job.id} · {@unity_job.state}</h3>
          <p>Commit {@unity_job.head_sha}</p>
          <p>
            Started {@unity_job.started_at || "pending"} · Finished {@unity_job.finished_at ||
              "pending"}
          </p>
          <pre class="overflow-auto whitespace-pre-wrap">{@unity_job.log_tail}</pre>
        </article>
      </section>
    </.workspace_page>
    """
  end
end
