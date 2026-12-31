import { createElement as h, useEffect, useRef, useState } from 'react'
import { Button, Input, gatewayActivationEpoch, host, useGatewayActivationEpoch, useValue } from '@hermes/plugin-sdk'

const muted = { color: 'var(--ui-text-secondary)', fontSize: 13, lineHeight: 1.5 }
const bar = { display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 10 }
const stack = { display: 'grid', gap: 14, minWidth: 0 }
const columns = { ...stack, gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 240px), 1fr))' }
const card = { ...stack, background: 'var(--ui-bg-card)', borderRadius: 12, padding: 18 }
const warning = { color: 'var(--ui-red)', fontSize: 13 }
const okText = { color: 'var(--ui-green, #2e7d32)', fontSize: 13, fontWeight: 500 }
const pill = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: 6,
  padding: '2px 8px',
  borderRadius: 999,
  fontSize: 12,
  fontWeight: 500,
  background: 'var(--ui-bg-elevated, rgba(128, 128, 128, 0.12))'
}
const cardBox = {
  ...stack,
  gap: 6,
  padding: 12,
  borderRadius: 8,
  background: 'var(--ui-bg-elevated, rgba(128, 128, 128, 0.08))'
}

function tokenKey(name) {
  return name.toUpperCase().replace(/[.-]/g, '_').replace(/^(?=\d)/, '_')
}

function validOrigin(value) {
  if (!/^https?:\/\/(?:[A-Za-z0-9._-]+|\[[0-9a-fA-F:]+\])(?::\d+)?$/.test(value)) return false
  try {
    const url = new URL(value)
    return url.port !== '0'
  } catch { return false }
}

function validAgentUrl(value) {
  if (!value || /[\s\\#?\x00-\x1f]/.test(value) || value.includes('${')) return false
  try {
    const url = new URL(value)
    return (url.protocol === 'http:' || url.protocol === 'https:') &&
      Boolean(url.hostname) && url.port !== '0' && !url.username && !url.password
  } catch { return false }
}

function issue(rows, row, field) {
  const value = row[field]
  if (!value) return 'Required'
  if (field === 'agent') {
    if (!/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$/.test(value)) return 'Start with a letter or digit. Use up to 64 letters, digits, dots, underscores or hyphens.'
    if (rows.some(other => row !== other && tokenKey(other.agent) === tokenKey(value))) return 'Choose another name. These agents would share a token key.'
  } else if (!validAgentUrl(value)) return 'Enter a valid HTTP or HTTPS A2A agent URL.'
}

function normalizeProfiles(list) {
  return Array.isArray(list) ? [...list] : ['default']
}

function comparableRows(rows) {
  return rows.map(({ agent, url, allowed_profiles }) => ({
    agent,
    url,
    allowed_profiles: normalizeProfiles(allowed_profiles)
  }))
}

function urlChangedForSaved(row, original) {
  return Boolean(original && row.has_secret && original.agent === row.agent && original.url !== row.url)
}

function AgentCardSummary({ card: agentCard }) {
  if (!agentCard || (!agentCard.name && !agentCard.description && !(agentCard.skills && agentCard.skills.length))) {
    return null
  }
  const skills = Array.isArray(agentCard.skills) ? agentCard.skills : []
  const proto = agentCard.protocol_version ? 'A2A ' + agentCard.protocol_version : null
  const mode = typeof agentCard.push_notifications === 'boolean'
    ? (agentCard.push_notifications ? 'Push' : 'Polling')
    : null
  return h('div', { style: cardBox },
    h('div', { style: bar },
      h('strong', { style: { fontSize: 13 } }, agentCard.name || 'Agent Card'),
      proto && h('span', { style: pill }, proto),
      mode && h('span', { style: pill }, mode),
      agentCard.checked_at && h('span', { style: muted }, 'Checked ' + agentCard.checked_at)
    ),
    agentCard.description && h('p', { style: { ...muted, margin: 0 } }, agentCard.description),
    skills.length > 0 && h('div', { style: { ...bar, gap: 6 } },
      ...skills.map((skill, idx) => {
        const label = typeof skill === 'string' ? skill : (skill?.name || skill?.id || '')
        const title = typeof skill === 'object' && skill?.description ? skill.description : ''
        return h('span', { key: label + '-' + idx, style: pill, title }, label)
      })
    )
  )
}

function ReceiverBanner({ receiver }) {
  const ready = Boolean(receiver?.ready)
  const pushEnabled = Boolean(receiver?.push_enabled)
  const badge = !ready ? 'Unavailable' : (pushEnabled ? 'Push & polling ready' : 'Polling ready')
  return h('section', { style: card },
    h('div', { style: bar },
      h('strong', null, 'Host broker'),
      h('span', { style: { ...pill, ...(ready ? okText : warning) } }, badge)
    ),
    !ready && receiver?.error && h('p', { style: { ...muted, margin: 0 } }, receiver.error)
  )
}

function ConnectionTest({ row, original, rest, saving, valid, onCard }) {
  const [result, setResult] = useState(null)
  const latestRef = useRef({ agent: row.agent, url: row.url })
  latestRef.current = { agent: row.agent, url: row.url }
  const current = result?.rowId === row.id && result?.agent === row.agent && result?.url === row.url ? result : null

  async function test() {
    const { id: rowId, agent, url, token } = row
    setResult({ rowId, agent, url, pending: true })
    try {
      const response = await rest('/a2a/v1/agents/test', {
        method: 'POST',
        body: { agent, url, token }
      })
      if (latestRef.current.agent !== agent || latestRef.current.url !== url) return
      setResult({ rowId, agent, url, ok: response.ok, message: response.message })
      if (response.ok && response.card && onCard) onCard(response.card, agent, url)
    } catch (err) {
      if (latestRef.current.agent !== agent || latestRef.current.url !== url) return
      setResult({ rowId, agent, url, ok: false, message: err.message || 'Connection test failed.' })
    }
  }

  return h('div', { style: { ...bar, flex: '1 1 240px' } },
    h(Button, {
      type: 'button',
      variant: 'outline',
      disabled: saving || !valid || current?.pending,
      onClick: test
    }, current?.pending ? 'Testing…' : 'Test connection'),
    h('span', {
      role: 'status',
      style: { ...muted, flex: '1 1 180px', ...(current?.ok === false ? warning : {}) }
    }, current?.message || '')
  )
}

function ReadOnlyProfileView({ data, onReload }) {
  const agents = Array.isArray(data.agents) ? data.agents : []
  return h('div', { style: stack },
    h(ReceiverBanner, { receiver: data.receiver }),
    h('section', { style: card },
      h('strong', null, 'Host settings are managed on the default profile'),
      h('p', { style: { ...muted, margin: 0 } },
        'Switch to the default profile to edit host Remote Agent settings.'),
      h('div', { style: bar },
        h(Button, { type: 'button', variant: 'outline', onClick: onReload }, 'Reload')
      )
    ),
    h('h2', { style: { fontSize: 17, fontWeight: 600, margin: 0 } },
      'Remote agents available on ' + (data.profile || 'this profile')),
    !agents.length
      ? h('p', { style: muted }, 'No remote agents are allowed for this profile.')
      : agents.map(agent => h('section', { key: agent.agent, style: card },
          h('div', { style: bar },
            h('strong', null, agent.agent),
            h('span', { style: pill }, agent.has_secret ? 'Secret configured' : 'Missing secret')
          ),
          h(AgentCardSummary, { card: agent.card })
        ))
  )
}

function Editor({ epoch, rest }) {
  const nextId = useRef(0)
  const [saved, setSaved] = useState(null)
  const [base, setBase] = useState('')
  const [rows, setRows] = useState([])
  const [profiles, setProfiles] = useState([])
  const [receiver, setReceiver] = useState(null)
  const [readOnlyData, setReadOnlyData] = useState(null)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState('')
  const [reload, setReload] = useState(0)

  function load(data) {
    if (!data || typeof data !== 'object' || !Array.isArray(data.agents)) {
      throw new Error('Update Wing Companion to match this editor.')
    }
    if (data.scope !== 'host' || data.writable === false) {
      setReadOnlyData(data)
      setSaved(null)
      return
    }
    if (typeof data.callback_base_url !== 'string' ||
        data.agents.some(row => typeof row.has_secret !== 'boolean')) {
      throw new Error('Update Wing Companion to match this editor.')
    }
    setReadOnlyData(null)
    const initial = data.agents.map(agent => ({
      ...agent,
      id: nextId.current++,
      token: '',
      allowed_profiles: normalizeProfiles(agent.allowed_profiles)
    }))
    setBase(data.callback_base_url)
    setRows(initial)
    setProfiles(Array.isArray(data.profiles) ? data.profiles : [{ profile: 'default', wing_installed: true }])
    setReceiver(data.receiver || null)
    setSaved({ revision: data.revision, base: data.callback_base_url, rows: initial })
  }

  useEffect(() => {
    let active = true
    rest('/a2a/v1/config').then(data => {
      if (active && epoch === gatewayActivationEpoch()) load(data)
    }).catch(err => {
      if (active) setError(err.message || 'Could not load Remote Agent settings.')
    })
    return () => { active = false }
  }, [epoch, reload, rest])

  const triggerReload = () => {
    setError('')
    setSaved(null)
    setReadOnlyData(null)
    setNotice('')
    setReload(r => r + 1)
  }

  if (readOnlyData) {
    return h(ReadOnlyProfileView, { data: readOnlyData, onReload: triggerReload })
  }

  const retry = h(Button, {
    type: 'button',
    variant: 'outline',
    disabled: saving,
    onClick: triggerReload
  }, saved ? 'Discard and reload' : 'Retry')

  if (!saved) {
    return error
      ? h('div', { style: stack },
          h('span', { role: 'alert', style: warning }, error),
          h('p', { style: muted }, 'Check that Wing Companion is installed and enabled on the gateway.'),
          retry)
      : h('p', { role: 'status' }, 'Loading Remote Agent settings…')
  }

  const currentComparable = comparableRows(rows)
  const dirty = base !== saved.base || rows.some(row => row.token || row.clear_token) ||
    JSON.stringify(currentComparable) !== JSON.stringify(comparableRows(saved.rows))
  const invalid = (Boolean(base) && !validOrigin(base)) ||
    rows.some(row => {
      const original = saved.rows.find(item => item.id === row.id)
      const needsFreshSecret = urlChangedForSaved(row, original) && !row.clear_token
      return (needsFreshSecret && !row.token) ||
        ['agent', 'url'].some(field => issue(rows, row, field))
    })

  function edit(next, address = base) {
    setRows(next)
    setBase(address)
    setNotice('')
    setError('')
  }

  function toggleProfile(row, profileName, checked) {
    const current = normalizeProfiles(row.allowed_profiles)
    const nextProfiles = checked
      ? (current.includes(profileName) ? current : [...current, profileName])
      : current.filter(name => name !== profileName)
    edit(rows.map(item => item === row ? { ...row, allowed_profiles: nextProfiles } : item))
  }

  async function save(event) {
    event.preventDefault()
    if (!dirty || invalid || saving || gatewayActivationEpoch() !== epoch) return
    setSaving(true)
    setError('')
    try {
      const result = await rest('/a2a/v1/config', {
        method: 'PUT',
        body: {
          revision: saved.revision,
          callback_base_url: base,
          agents: rows.map(row => ({
            agent: row.agent,
            url: row.url,
            token: row.token,
            clear_token: Boolean(row.clear_token),
            allowed_profiles: normalizeProfiles(row.allowed_profiles)
          }))
        }
      })
      if (gatewayActivationEpoch() !== epoch) return
      if (result.callback_base_url !== base ||
          JSON.stringify(comparableRows(result.agents)) !== JSON.stringify(currentComparable)) {
        throw new Error('The saved configuration changed. Reload to check it.')
      }
      load(result)
      setNotice('Saved. Host broker changes apply immediately for new delegations.')
    } catch (err) {
      setError(err.message || 'Could not save Remote Agent settings.')
    } finally {
      setSaving(false)
    }
  }

  function input(row, field, title, placeholder) {
    const problem = issue(rows, row, field)
    const show = problem && row[field] !== ''
    const hint = 'wing-a2a-' + row.id + '-' + field
    return h('label', { style: { ...stack, alignContent: 'start', gap: 6 } },
      h('span', { style: { fontSize: 13, fontWeight: 500 } }, title),
      h(Input, {
        value: row[field],
        placeholder,
        disabled: saving,
        autoFocus: row.fresh && field === 'agent',
        autoComplete: 'off',
        spellCheck: false,
        'aria-invalid': Boolean(show),
        'aria-describedby': show ? hint : undefined,
        onChange: event => {
          const value = event.target.value.trim()
          const next = { ...row, [field]: value }
          if (field === 'agent') {
            next.has_secret = saved.rows.some(item => item.id === row.id && item.agent === value && item.has_secret)
          }
          edit(rows.map(item => item === row ? next : item))
        }
      }),
      show && h('span', { id: hint, style: warning }, problem)
    )
  }

  return h('form', { onSubmit: save, style: stack },
    h(ReceiverBanner, { receiver }),
    h('section', { style: card },
      h('label', { style: { ...stack, gap: 6 } },
        h('strong', null, 'Callback base URL (optional)'),
        h(Input, {
          value: base,
          disabled: saving,
          spellCheck: false,
          autoComplete: 'off',
          placeholder: 'https://gateway.example.org',
          onChange: e => edit(rows, e.target.value.trim())
        })
      ),
      h('p', { style: base && !validOrigin(base) ? warning : { ...muted, overflowWrap: 'anywhere', margin: 0 } },
        !base
          ? 'Optional. Leave blank to use standard A2A GetTask polling. Set an origin reaching port 8644 to receive instant push notifications.'
          : validOrigin(base)
            ? 'Push-capable agents send updates to ' + base + '/a2a/notifications'
            : 'Enter an HTTP or HTTPS callback base URL without a path or trailing slash.')
    ),
    h('div', { style: bar },
      h('h2', { style: { fontSize: 17, fontWeight: 600, marginRight: 'auto' } }, 'Remote agents'),
      h(Button, {
        type: 'button',
        variant: 'outline',
        disabled: saving,
        onClick: () => edit([
          ...rows,
          {
            id: nextId.current++,
            agent: '',
            url: '',
            token: '',
            has_secret: false,
            allowed_profiles: ['default'],
            card: null,
            fresh: true
          }
        ])
      }, '+ Add remote agent')
    ),
    !rows.length && h('p', { style: muted }, 'Add any A2A-compliant remote agent (stored in Hermes a2a_agents).'),
    ...rows.map((row, i) => {
      const original = saved.rows.find(item => item.id === row.id)
      const needsFreshSecret = urlChangedForSaved(row, original) && !row.clear_token
      const knownNames = new Set(profiles.map(p => p.profile))
      const extraProfiles = normalizeProfiles(row.allowed_profiles)
        .filter(name => !knownNames.has(name))
        .map(name => ({ profile: name, wing_installed: false }))
      const allProfiles = [...profiles, ...extraProfiles]
      const hasSibling = normalizeProfiles(row.allowed_profiles).some(name => name !== 'default')

      return h('section', {
        key: row.id,
        role: 'group',
        'aria-label': 'Remote agent ' + (i + 1),
        style: card
      },
        h('div', { style: columns },
          input(row, 'agent', 'Agent name', 'researcher'),
          input(row, 'url', 'A2A agent URL', 'http://127.0.0.1:9900')
        ),
        h('label', { style: { ...stack, gap: 6 } },
          h('span', { style: { fontSize: 13, fontWeight: 500 } }, 'Bearer token (optional)'),
          h(Input, {
            type: 'password',
            autoComplete: 'new-password',
            spellCheck: false,
            autoCapitalize: 'none',
            value: row.token,
            disabled: saving,
            placeholder: needsFreshSecret
              ? 'Enter a fresh bearer token for the new URL'
              : row.has_secret && !row.clear_token
                ? 'Leave blank to keep the saved token'
                : 'Optional bearer token (leave blank for open/local peers)',
            onChange: event => edit(rows.map(item =>
              item === row ? { ...row, token: event.target.value.trim(), clear_token: false } : item))
          }),
          needsFreshSecret && !row.token && h('span', { style: warning },
            "Enter a fresh bearer token (or clear the saved token) when changing an agent's URL.")
        ),
        h('div', { style: { ...stack, gap: 8 } },
          h('span', { style: { fontSize: 13, fontWeight: 500 } }, 'Allowed profiles'),
          h('div', { style: bar },
            ...allProfiles.map(entry => {
              const checked = normalizeProfiles(row.allowed_profiles).includes(entry.profile)
              return h('label', {
                key: entry.profile,
                style: { ...pill, cursor: saving ? 'default' : 'pointer' }
              },
                h('input', {
                  type: 'checkbox',
                  checked,
                  disabled: saving,
                  onChange: event => toggleProfile(row, entry.profile, event.target.checked)
                }),
                h('span', null, entry.profile),
                h('span', { style: muted }, entry.wing_installed ? '(Wing installed)' : '(Wing not installed)')
              )
            })
          ),
          hasSibling && h('p', { style: { ...muted, margin: 0 } },
            'Sibling profiles also need Wing Companion installed and the wing_a2a toolset enabled.')
        ),
        h(AgentCardSummary, { card: row.card }),
        h('div', { style: bar },
          h(ConnectionTest, {
            row,
            original,
            rest,
            saving,
            valid: !issue(rows, row, 'agent') && !issue(rows, row, 'url'),
            onCard: (discovered, testedAgent, testedUrl) => setRows(prev =>
              prev.map(item =>
                item.id === row.id && item.agent === testedAgent && item.url === testedUrl
                  ? { ...item, card: discovered }
                  : item))
          }),
          h(Button, {
            type: 'button',
            variant: 'ghost',
            disabled: saving,
            'aria-label': 'Remove ' + (row.agent || 'agent ' + (i + 1)),
            onClick: () => edit(rows.filter(item => item !== row))
          }, 'Remove')
        )
      )
    }),
    h('p', { style: muted },
      'Default profile · Saving enables wing_a2a for local chats when default is allowed. Secrets stay in default .env and are never written to config.yaml.'),
    error && h('div', { style: bar }, h('p', { role: 'alert', style: warning }, error), retry),
    h('div', { style: { ...bar, justifyContent: 'flex-end' } },
      h('span', { role: 'status', style: { ...muted, marginRight: 'auto' } },
        notice || (invalid ? 'Complete the callback and remote agent settings.' : dirty ? 'Unsaved changes' : '')),
      dirty && h(Button, {
        type: 'button',
        variant: 'ghost',
        disabled: saving,
        onClick: () => edit(saved.rows, saved.base)
      }, 'Discard changes'),
      h(Button, { type: 'submit', disabled: !dirty || invalid || saving }, saving ? 'Saving…' : 'Save changes')
    )
  )
}

function Settings({ rest }) {
  const epoch = useGatewayActivationEpoch()
  const connected = useValue(host.state.gateway) === 'open'
  return connected
    ? h(Editor, { key: epoch, epoch, rest })
    : h('p', { role: 'status' }, 'Connect to the Hermes gateway to edit Wing Companion Remote Agents.')
}

export default {
  id: 'wing',
  name: 'Wing Companion',
  register(ctx) {
    ctx.registerSettingsPage({
      id: 'remote-agents',
      title: 'Wing Companion',
      icon: 'organization',
      render: () => h(Settings, { rest: ctx.rest })
    })
  }
}
