import React, { useEffect, useRef, useState } from 'react';
import { BodyShort, Button, Checkbox, Heading, HGrid, HStack, Select } from '@navikt/ds-react';
import { TrashIcon } from '@navikt/aksel-icons';
import { ModelPicker, modelChain } from './models';
import { AutosaveStatus, useAutosave } from './autosave.jsx';
import { useConfirmDialog } from './shared';

export const stageNames = ['Recon & sandbox', 'Hypothesis', 'Counter-analysis', 'Validation', 'Exploit', 'Reporting', 'Submit to GitHub'];
const intervals = [[60, 'Every hour'], [360, 'Every 6 hours'], [720, 'Every 12 hours'], [1440, 'Daily'], [10080, 'Weekly']];
const chainText = value => modelChain(value).join(' → ');

function PhaseModel({ phase, name, saved, inherited, save, control }) {
  const initial = modelChain(saved);
  const [value, setValue] = useState(initial);
  const [expanded, setExpanded] = useState(false);
  const editor = useRef(null);
  const choose = useRef(null);
  const returnFocus = useRef(false);
  useEffect(() => {
    const next = modelChain(saved);
    setValue(current => JSON.stringify(current) === JSON.stringify(next) ? current : next);
  }, [JSON.stringify(saved)]);
  useEffect(() => {
    if (expanded) {
      editor.current?.querySelector('winnow-combobox')?.input?.focus();
    } else if (returnFocus.current) {
      returnFocus.current = false;
      choose.current?.focus();
    }
  }, [expanded]);
  const status = useAutosave(value, initial, models => save('phase_model', {phase, models}, null));
  const overridden = value.length > 0;
  // An override is always shown expanded. Only the inherited default is a
  // compact row, so an override can never be mistaken for a default at a glance.
  const editorOpen = overridden || expanded;
  function changeModels(next) {
    setValue(next);
    if (!next.length) {
      returnFocus.current = true;
      setExpanded(false);
    }
  }
  function leaveEditor(event) {
    if (event.currentTarget.contains(event.relatedTarget)) return;
    setExpanded(false);
  }
  return <section className="stage-card">
    <div className="stage-row">
      {control}
      {!editorOpen && <div className="stage-model-summary">
        <Button ref={choose} type="button" size="small" variant="tertiary"
          onClick={() => setExpanded(true)}>Choose model</Button>
        <span className="stage-model-default" title={`default: ${chainText(inherited)}`}>
          {`default: ${chainText(inherited)}`}
        </span>
        <AutosaveStatus status={status}/>
      </div>}
    </div>
    {editorOpen && <div ref={editor} className="stage-model-editor" onBlur={leaveEditor}>
      <HStack className="stage-model-editor-row" gap="space-12" align="end">
        <ModelPicker label={`${name} models`} description="Models are tried in order of selection." showChain={false}
          value={value} onChange={changeModels}/>
        <Button type="button" size="small" variant="tertiary" data-color="danger" className="stage-model-clear"
          icon={<TrashIcon aria-hidden/>} onClick={() => changeModels([])}>Clear</Button>
      </HStack>
    </div>}
  </section>;
}

function Scanner({ profile, busy, save }) {
  const run = profile.run;
  const offline = ['offline', 'unavailable'].includes(profile.service);
  const [confirm, confirmDialog] = useConfirmDialog();
  async function toggle() {
    if (run.enabled || await confirm({title: 'Enable automatic scanning?',
      description: 'A cycle starts when the interval has elapsed, using the saved phases and models.',
      confirmLabel: 'Enable scanner'})) await save('enabled', !run.enabled);
  }
  const options = intervals.some(([value]) => value === run.interval_minutes) ? intervals : [...intervals, [run.interval_minutes, `Every ${run.interval_minutes} minutes`]];
  return <section className="stage-card stack scanner-card">
    <Heading level="3" size="small">Scanner</Heading>
    <div><Button disabled={busy} onClick={toggle}>{run.enabled ? 'Pause scanner' : 'Enable scanner'}</Button></div>
    <HGrid className="aligned-fields stage-field-grid" gap="space-12 space-24"
      columns={{xs: 1, sm: "repeat(2, minmax(0, 20rem))"}}>
      <Select label="Cycle interval" value={run.interval_minutes} disabled={busy} onChange={e => save('interval_minutes', Number(e.target.value))}>
        {options.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</Select>
      <Select label="Targets at once" description="How many targets a cycle scans in parallel." value={run.jobs || 1} disabled={busy} onChange={e => save('jobs', Number(e.target.value))}>
        {Array.from({length: 8}, (_, index) => <option key={index + 1} value={index + 1}>{index + 1}</option>)}</Select>
    </HGrid>
    <BodyShort size="small" role="status">{offline ? 'The scanner service is not running on this host. Start it with: systemctl --user start tokens-4-patches-scan.service'
      : run.enabled ? 'Scanner enabled. A cycle starts when the interval has elapsed, so enabling it can start one now.'
      : 'Scanner paused. Enable it to run automatic cycles.'}</BodyShort>
    {!profile.docker && <BodyShort size="small" role="alert">Docker is not reachable from the service session. On the host, run: sudo bash bootstrap/docker_access.sh</BodyShort>}
    {confirmDialog}
  </section>;
}

export function StageCards({ profile, repo = null, busy, change }) {
  const [error, setError] = useState(false);
  const [confirm, confirmDialog] = useConfirmDialog();
  if (!profile) return <BodyShort role="status">Saved stage settings could not be read. Check the schedule and override files before editing.</BodyShort>;
  const override = repo ? profile.targets[repo] : null;
  const selected = override?.phases ?? profile.phases;
  const settings = profile.submission;
  const targetAllows = !override?.excluded;
  async function save(field, value, message = 'Scanner settings saved.') {
    const ok = await change('/api/report-stages', {repo, field, value}, message);
    setError(!ok);
    return ok;
  }
  return <div className="stack">
    {!repo && <Scanner profile={profile} busy={busy} save={save}/>}
    {repo && <BodyShort className="muted">Phases and models for this target. A target selection replaces the global one, and a blank model inherits the global phase model.</BodyShort>}
    {repo && <BodyShort size="small">{override?.phases ? `Target phase selection: ${selected.join(', ')}` : `Using global phase selection: ${selected.join(', ')}`}</BodyShort>}
    <div className="phase-list">{stageNames.map((name, index) => {
      const id = String(index + 1), advisory = id === '7';
      const inherited = modelChain((repo && profile.models[id]) || profile.base_models || profile.base);
      const savedModel = modelChain(repo ? override?.models?.[id] : profile.models[id]);
      const control = <Checkbox disabled={busy} checked={advisory ? (repo ? targetAllows : settings.submit_advisories) : selected.includes(id)}
        onChange={e => save(advisory ? 'submit_advisories' : 'phase_enabled', advisory ? e.target.checked : {phase: id, enabled: e.target.checked})}>
        {advisory && repo ? 'Allow GitHub submission for this target' : name}</Checkbox>;
      if (!advisory) return <PhaseModel key={`${repo}:${id}`} phase={id} name={name}
        saved={savedModel} inherited={inherited} save={save} control={control}/>;
      return <section key={id} className="stage-card">
        <div className="stage-row">{control}</div>
        <div className="stage-settings stack">
          {repo ? <BodyShort size="small">{settings.submit_advisories ? (targetAllows ? 'Included in global submissions.' : 'Excluded for this target.') : 'Global submission is off.'} Mode and cycle limit come from global settings.</BodyShort>
            : <><HGrid className="aligned-fields stage-field-grid" gap="space-12 space-24"
                columns={{xs: 1, sm: "repeat(2, minmax(0, 20rem))"}}>
                <Select label="GitHub submission type" value={settings.advisory_mode} disabled={busy} onChange={e => save('advisory_mode', e.target.value)}>
                  <option value="report">Private report</option><option value="advisory">Draft security advisory</option></Select>
                <Select label="Maximum advisories per cycle" value={settings.max_advisories_per_cycle} disabled={busy} onChange={e => save('max_advisories_per_cycle', Number(e.target.value))}>
                  {Array.from({length:10}, (_, i) => <option key={i+1}>{i+1}</option>)}</Select>
              </HGrid>
              <HGrid className="aligned-fields stage-field-grid" gap="space-12 space-24"
                columns={{xs: 1, sm: "repeat(2, minmax(0, 20rem))"}}>
                <Select label="Minimum severity" description="Automatic submission skips findings rated below this." value={settings.advisory_min_severity} disabled={busy} onChange={e => save('advisory_min_severity', e.target.value)}>
                  <option value="info">Info</option><option value="low">Low</option><option value="medium">Medium</option><option value="high">High</option><option value="critical">Critical</option></Select>
                <Select label="Minimum confidence" description="Automatic submission skips findings rated below this." value={settings.advisory_min_confidence} disabled={busy} onChange={e => save('advisory_min_confidence', e.target.value)}>
                  <option value="low">Low</option><option value="medium">Medium</option><option value="high">High</option><option value="confirmed">Confirmed</option></Select>
              </HGrid>
              <Checkbox checked={settings.advisory_dry_run} disabled={busy}
                description="Save what would be sent without creating a report or advisory on GitHub."
                onChange={async e => {
                  if (e.target.checked || await confirm({title: 'Allow real GitHub submissions?',
                    description: 'An automatic cycle may create a private report or draft advisory without another preview.',
                    confirmLabel: 'Allow submissions', danger: true})) save('advisory_dry_run', e.target.checked);
                }}>Preview only (dry run)</Checkbox></>}
        </div></section>;
    })}</div>
    {repo && <div><Button type="button" variant="secondary" disabled={busy} onClick={() => save('inherit_reporting', true)}>Match global phase selection and inclusion</Button></div>}
    {error && <BodyShort role="alert">Change not saved. Check the saved settings and keep at least one phase selected.</BodyShort>}
    {confirmDialog}
  </div>;
}
