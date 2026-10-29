defmodule TournamentUi.CampaignLoop do
  @moduledoc """
  Read-only projection of the Python-owned `campaign_loop_*` tables. `load/2` returns
  `%{lanes, activity, comments, collaborators, active_invites, gate_specs, union_gate_specs,
  unions, latest_union, notifications, unread_count, summary}`; each lane carries `work_order`
  (latest revision), `work_orders`, `gate_attempts`, `evaluations`/`reviews`, `blockers`,
  `validation_stamp(s)`, `fresh?`, `assignments`, `comments`. Every table is queried on its
  own so a partially migrated DB still renders what it has; malformed JSON fails closed.
  """

  alias Exqlite.Sqlite3
  alias TournamentUi.Db

  @lane_keys ~w(id campaign_id finding_id lane_key title assignee status max_review_rounds
                current_round standing_points standing_played standing_rank source_pin
                current_content_digest created_at updated_at)a

  @doc "Projection for `campaign_id`; notifications are only the non-empty `viewer`'s own rows, never another inbox."
  def load(campaign_id, viewer \\ nil)

  def load(campaign_id, viewer) when is_integer(campaign_id) do
    gate_specs = gate_specs(campaign_id)
    union_gate_specs = union_gate_specs(campaign_id)
    work_orders = work_orders(campaign_id) |> group_by_lane()
    gate_attempts = gate_attempts(campaign_id) |> group_by_lane()
    evaluations = evaluations(campaign_id) |> group_by_lane()
    validation_stamps = validation_stamps(campaign_id) |> group_by_lane()
    assignments = assignments(campaign_id) |> group_by_lane()
    comments = comments(campaign_id)
    comments_by_lane = comments |> Enum.reject(&is_nil(&1.lane_id)) |> group_by_lane()

    lanes =
      campaign_id
      |> lanes()
      |> Enum.map(fn lane ->
        lane_work_orders = Map.get(work_orders, lane.id, [])
        lane_gates = Map.get(gate_attempts, lane.id, [])
        lane_evaluations = Map.get(evaluations, lane.id, [])
        lane_stamps = Map.get(validation_stamps, lane.id, [])
        latest_work_order = List.last(lane_work_orders)
        latest_stamp = List.last(lane_stamps)
        blockers = current_blockers(lane_evaluations, lane.current_round)

        Map.merge(lane, %{
          work_order: latest_work_order,
          work_orders: lane_work_orders,
          gate_specs: gate_specs,
          gate_attempts: lane_gates,
          evaluations: lane_evaluations,
          reviews: lane_evaluations,
          blockers: blockers,
          validation_stamp: latest_stamp,
          validation_stamps: lane_stamps,
          fresh?: fresh?(lane.current_content_digest, latest_work_order, latest_stamp),
          assignments: Map.get(assignments, lane.id, []),
          comments: Map.get(comments_by_lane, lane.id, [])
        })
      end)

    notifications = notifications_for(campaign_id, viewer)
    union_gate_attempts = union_gate_attempts(campaign_id) |> Enum.group_by(& &1.union_id)
    approvals = ship_approvals(campaign_id) |> Enum.group_by(& &1.union_id)
    lanes_by_id = Map.new(lanes, &{&1.id, &1})

    unions =
      campaign_id
      |> unions()
      |> Enum.map(fn union ->
        Map.merge(union, %{
          gate_specs: union_gate_specs,
          gate_attempts: Map.get(union_gate_attempts, union.id, []),
          approvals: Map.get(approvals, union.id, []),
          fresh?: union_fresh?(union, lanes_by_id)
        })
      end)

    %{
      lanes: lanes,
      activity: activity(campaign_id),
      comments: comments,
      collaborators: collaborators(campaign_id),
      active_invites: active_invites(campaign_id),
      gate_specs: gate_specs,
      union_gate_specs: union_gate_specs,
      unions: unions,
      latest_union: List.last(unions),
      notifications: notifications,
      unread_count: Enum.count(notifications, &(&1.status == "unread")),
      summary: summarize(lanes)
    }
  end

  def load(campaign_id, viewer) when is_binary(campaign_id) do
    case Integer.parse(campaign_id) do
      {id, ""} -> load(id, viewer)
      _ -> empty_projection()
    end
  end

  def load(_, _), do: empty_projection()

  @doc "Unexpired invitation grants whose member role still matches."
  def active_invites(campaign_id) when is_integer(campaign_id) do
    sql = """
    SELECT i.id, i.user_id, i.role, i.expires_at, i.created_by, i.created_at
    FROM campaign_loop_invite i
    JOIN campaign_loop_member m
      ON m.campaign_id=i.campaign_id
     AND m.user_id=i.user_id
     AND m.role=i.role
    WHERE i.campaign_id=? AND i.expires_at>datetime('now')
    ORDER BY i.expires_at, i.id
    """

    fetch(sql, [campaign_id], ~w(id user_id role expires_at created_by created_at)a)
  end

  def active_invites(_), do: []

  @doc "Notifications for one campaign and one viewer, newest first."
  def notifications_for(campaign_id, viewer)
      when is_integer(campaign_id) and is_binary(viewer) do
    viewer = String.trim(viewer)

    if viewer == "" do
      []
    else
      sql = """
      SELECT n.id, n.campaign_id, n.recipient, n.activity_id, n.kind, n.status,
             n.created_at, n.read_at, a.lane_id, a.actor, a.event_type, a.detail_json
      FROM campaign_loop_notification n
      JOIN campaign_loop_activity a ON a.id = n.activity_id
      WHERE n.campaign_id = ? AND n.recipient = ?
      ORDER BY n.created_at DESC, n.id DESC
      """

      sql
      |> fetch(
        [campaign_id, viewer],
        ~w(id campaign_id recipient activity_id kind status created_at read_at lane_id actor
           event_type detail)a,
        detail: :map
      )
      |> Enum.map(&Map.put(&1, :read?, &1.status == "read"))
    end
  end

  def notifications_for(_, _), do: []

  defp union_gate_specs(campaign_id) do
    sql = """
    SELECT id, campaign_id, ordinal, name, required, command, config_json
    FROM campaign_loop_union_gate_spec
    WHERE campaign_id = ? ORDER BY ordinal, id
    """

    fetch(sql, [campaign_id], ~w(id campaign_id ordinal name required? command config)a,
      required?: :bool,
      config: :map
    )
  end

  defp unions(campaign_id) do
    sql = """
    SELECT id, campaign_id, revision, status, content_digest, members_json,
           created_by, provenance_json, created_at, shipped_at
    FROM campaign_loop_union
    WHERE campaign_id = ? ORDER BY revision, id
    """

    fetch(
      sql,
      [campaign_id],
      ~w(id campaign_id revision status content_digest members created_by provenance created_at
         shipped_at)a,
      members: :list,
      provenance: :map
    )
  end

  defp union_gate_attempts(campaign_id) do
    sql = """
    SELECT r.id, r.union_id, r.ordinal, r.gate_name, r.verdict,
           r.output_json, r.provenance_json, r.created_at
    FROM campaign_loop_union_gate_run r
    JOIN campaign_loop_union u ON u.id = r.union_id
    WHERE u.campaign_id = ? ORDER BY r.union_id, r.ordinal, r.id
    """

    fetch(
      sql,
      [campaign_id],
      ~w(id union_id ordinal gate_name verdict output provenance created_at)a,
      output: :map,
      provenance: :map
    )
  end

  defp ship_approvals(campaign_id) do
    sql = """
    SELECT a.id, a.union_id, a.decision, a.approver, a.scope_json,
           a.union_digest, a.reason, a.provenance_json, a.created_at
    FROM campaign_loop_ship_approval a
    JOIN campaign_loop_union u ON u.id = a.union_id
    WHERE u.campaign_id = ? ORDER BY a.union_id, a.id
    """

    fetch(
      sql,
      [campaign_id],
      ~w(id union_id decision approver scope union_digest reason provenance created_at)a,
      scope: :map,
      provenance: :map
    )
  end

  defp lanes(campaign_id) do
    sql = """
    SELECT #{Enum.join(@lane_keys, ", ")}
    FROM campaign_loop_lane
    WHERE campaign_id = ?
    ORDER BY COALESCE(standing_rank, 2147483647), lane_key, id
    """

    fetch(sql, [campaign_id], @lane_keys)
  end

  defp work_orders(campaign_id) do
    sql = """
    SELECT w.id, w.lane_id, w.revision, w.schema_version, w.work_order_json,
           w.lane_contract, w.contract_digest, w.content_digest, w.created_by,
           w.provenance_json, w.created_at
    FROM campaign_loop_work_order w
    JOIN campaign_loop_lane l ON l.id = w.lane_id
    WHERE l.campaign_id = ?
    ORDER BY w.lane_id, w.revision, w.id
    """

    fetch(
      sql,
      [campaign_id],
      ~w(id lane_id revision schema_version work_order lane_contract contract_digest
         content_digest created_by provenance created_at)a,
      work_order: :map,
      provenance: :map
    )
  end

  defp gate_specs(campaign_id) do
    sql = """
    SELECT id, campaign_id, ordinal, name, gate_kind, required, command, config_json
    FROM campaign_loop_gate_spec
    WHERE campaign_id = ?
    ORDER BY ordinal, id
    """

    fetch(
      sql,
      [campaign_id],
      ~w(id campaign_id ordinal name gate_kind required? command config)a,
      required?: :bool,
      config: :map
    )
  end

  defp gate_attempts(campaign_id) do
    sql = """
    SELECT g.id, g.lane_id, g.work_order_id, g.round_no, g.ordinal,
           g.gate_name, g.gate_kind, g.verdict, g.output_json,
           g.provenance_json, g.created_at
    FROM campaign_loop_gate_run g
    JOIN campaign_loop_lane l ON l.id = g.lane_id
    WHERE l.campaign_id = ?
    ORDER BY g.lane_id, g.round_no, g.ordinal, g.id
    """

    fetch(
      sql,
      [campaign_id],
      ~w(id lane_id work_order_id round_no ordinal gate_name gate_kind verdict output provenance
         created_at)a,
      output: :any,
      provenance: :map
    )
  end

  defp evaluations(campaign_id) do
    sql = """
    SELECT e.id, e.lane_id, e.work_order_id, e.round_no, e.reviewer, e.role,
           e.verdict, e.blockers_json, e.rubric_name, e.rubric_digest,
           e.parent_evaluation_id, e.provenance_json, e.created_at
    FROM campaign_loop_evaluation e
    JOIN campaign_loop_lane l ON l.id = e.lane_id
    WHERE l.campaign_id = ?
    ORDER BY e.lane_id, e.round_no, e.id
    """

    fetch(
      sql,
      [campaign_id],
      ~w(id lane_id work_order_id round_no reviewer role verdict blockers rubric_name
         rubric_digest parent_evaluation_id provenance created_at)a,
      blockers: :list,
      provenance: :map
    )
  end

  defp validation_stamps(campaign_id) do
    sql = """
    SELECT s.id, s.lane_id, s.work_order_id, s.content_digest, s.validated_by,
           s.provenance_json, s.created_at
    FROM campaign_loop_validation_stamp s
    JOIN campaign_loop_lane l ON l.id = s.lane_id
    WHERE l.campaign_id = ?
    ORDER BY s.lane_id, s.id
    """

    fetch(
      sql,
      [campaign_id],
      ~w(id lane_id work_order_id content_digest validated_by provenance created_at)a,
      provenance: :map
    )
  end

  defp assignments(campaign_id) do
    sql = """
    SELECT a.id, a.lane_id, a.assignee, a.assigned_by, a.provenance_json,
           a.created_at
    FROM campaign_loop_assignment a
    JOIN campaign_loop_lane l ON l.id = a.lane_id
    WHERE l.campaign_id = ?
    ORDER BY a.lane_id, a.id
    """

    fetch(sql, [campaign_id], ~w(id lane_id assignee assigned_by provenance created_at)a,
      provenance: :map
    )
  end

  defp comments(campaign_id) do
    sql = """
    SELECT id, campaign_id, lane_id, evaluation_id, author, body,
           provenance_json, created_at
    FROM campaign_loop_comment
    WHERE campaign_id = ?
    ORDER BY created_at, id
    """

    fetch(
      sql,
      [campaign_id],
      ~w(id campaign_id lane_id evaluation_id author body provenance created_at)a,
      provenance: :map
    )
  end

  defp activity(campaign_id) do
    sql = """
    SELECT id, campaign_id, lane_id, actor, event_type, detail_json,
           provenance_json, created_at
    FROM campaign_loop_activity
    WHERE campaign_id = ?
    ORDER BY created_at, id
    """

    fetch(
      sql,
      [campaign_id],
      ~w(id campaign_id lane_id actor event_type detail provenance created_at)a,
      detail: :any,
      provenance: :map
    )
  end

  defp collaborators(campaign_id) do
    presence = presence(campaign_id)

    sql = """
    SELECT campaign_id, user_id, role, notifications, joined_at
    FROM campaign_loop_member
    WHERE campaign_id = ?
    ORDER BY joined_at, user_id
    """

    sql
    |> fetch([campaign_id], ~w(campaign_id user_id role notifications? joined_at)a,
      notifications?: :bool
    )
    |> Enum.map(&Map.put(&1, :presence, Map.get(presence, &1.user_id)))
  end

  defp presence(campaign_id) do
    sql = """
    SELECT campaign_id, user_id,
           CASE
             WHEN state = 'active' AND last_seen_at < datetime('now', '-60 seconds')
               THEN 'offline'
             ELSE state
           END AS effective_state,
           context_json, last_seen_at
    FROM campaign_loop_presence
    WHERE campaign_id = ?
    ORDER BY last_seen_at, user_id
    """

    sql
    |> fetch([campaign_id], ~w(campaign_id user_id state context last_seen_at)a, context: :map)
    |> Map.new(&{&1.user_id, &1})
  end

  defp current_blockers(evaluations, current_round) do
    round_evaluations = Enum.filter(evaluations, &(&1.round_no == current_round))

    case round_evaluations |> Enum.filter(&(&1.role == "synthesis")) |> List.last() do
      nil ->
        round_evaluations
        |> Enum.filter(&(&1.verdict == "FAIL"))
        |> Enum.flat_map(& &1.blockers)
        |> Enum.uniq()

      %{verdict: "FAIL", blockers: blockers} ->
        blockers

      _ ->
        []
    end
  end

  defp fresh?(
         digest,
         %{id: work_order_id},
         %{content_digest: digest, work_order_id: work_order_id}
       )
       when is_binary(digest) and digest != "",
       do: true

  defp fresh?(_, _, _), do: false

  defp summarize(lanes) do
    %{
      lane_count: length(lanes),
      status_counts: Enum.frequencies_by(lanes, & &1.status),
      fresh_count: Enum.count(lanes, & &1.fresh?),
      blocked_count: Enum.count(lanes, &(&1.blockers != [])),
      ready_for_union_count: Enum.count(lanes, &(&1.status == "ready_for_union"))
    }
  end

  defp union_fresh?(union, lanes_by_id) do
    union.members != [] and
      Enum.all?(union.members, fn member ->
        case Map.get(lanes_by_id, member["lane_id"]) do
          %{fresh?: true, current_content_digest: digest} -> digest == member["content_digest"]
          _ -> false
        end
      end)
  end

  defp group_by_lane(rows), do: Enum.group_by(rows, & &1.lane_id)

  defp empty_projection do
    %{
      lanes: [],
      activity: [],
      comments: [],
      collaborators: [],
      active_invites: [],
      gate_specs: [],
      union_gate_specs: [],
      unions: [],
      latest_union: nil,
      notifications: [],
      unread_count: 0,
      summary: %{
        lane_count: 0,
        status_counts: %{},
        fresh_count: 0,
        blocked_count: 0,
        ready_for_union_count: 0
      }
    }
  end

  defp fetch(sql, params, keys, json \\ []), do: Db.rows(query(sql, params), keys, json)

  defp query(sql, params) do
    if File.exists?(Db.path()) do
      case Sqlite3.open(Db.path(), mode: :readonly) do
        {:ok, conn} -> Db.run(conn, sql, params, true)
        error -> error
      end
    else
      {:error, :no_db}
    end
  end
end
