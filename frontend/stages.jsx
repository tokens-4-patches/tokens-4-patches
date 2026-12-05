import React, { useState } from 'react';
import { BodyShort, Button, Checkbox, Select, TextField } from '@navikt/ds-react';

const names = ['Recon & sandbox', 'Find potential vulnerabilities', 'Challenge the findings', 'Validate findings', 'Develop exploits', 'Write a local report', 'Submit findings to GitHub'];

function ReportModel({ saved, inherited, busy, save }) {
  const [value, setValue] = useState(saved);
  return <form className="form-row" onSubmit={e => {e.preventDefault(); save('report_model', value.trim());}}>
    <TextField className="grow" size="small" label="Local report model" list="model-options" value={value} placeholder={inherited}
      description={`Leave blank to inherit ${inherited}.`} onChange={e => setValue(e.target.value)}/>
    <Button size="small" type="submit" disabled={busy || value.trim() === saved}>Save report model</Button></form>;
}

export function StageCards({ profile, repo = null, busy, change }) {
  const [error, setError] = useState(false);
  if (!profile) return <BodyShort role="status">Saved stage settings could not be read. Check the schedule and override files before editing.</BodyShort>;
  const override = repo ? profile.targets[repo] : null;
  const selected = override?.phases ?? profile.phases;
  const settings = profile.submission;
  const targetAllows = !override?.excluded;
  async function save(field, value) {
    const ok = await change('/api/report-stages', {repo, field, value}, 'Reporting settings saved.');
    setError(!ok);
  }
  return <div className="stack">
    <BodyShort className="muted">Saved scanner configuration. This deployment does not run the scanner. Phases 1–5 are shown for reference. Manual advisory submissions use the Findings page.</BodyShort>
    {repo && <BodyShort size="small">{override?.phases ? `Target phase selection: ${selected.join(', ')}` : `Using global phase selection: ${selected.join(', ')}`}</BodyShort>}
    <div className="phase-list">{names.map((name, index) => {
      const id = String(index + 1), editable = index >= 5, advisory = id === '7';
      const inherited = (repo && profile.models[id]) || profile.base;
      const savedModel = (repo ? override?.models?.[id] : profile.models[id]) || '';
      const modelSource = savedModel ? repo ? 'Target override' : 'Global phase model' : repo && profile.models[id] ? 'Global phase model' : 'Default model';
      return <section key={id} className="stage-card">
        <Checkbox disabled={busy || !editable} checked={advisory ? (repo ? targetAllows : settings.submit_advisories) : selected.includes(id)}
          onChange={e => save(advisory ? 'submit_advisories' : 'report_enabled', e.target.checked)}>
          {id}. {advisory && repo ? 'Allow GitHub submission for this target' : name}</Checkbox>
        <div className="phase-card-settings stack">{!editable ? <BodyShort size="small">{modelSource}: {savedModel || inherited}</BodyShort>
          : !advisory ? <ReportModel key={`${repo}:${savedModel}`} saved={savedModel} inherited={inherited} busy={busy} save={save}/>
          : repo ? <BodyShort size="small">{settings.submit_advisories ? (targetAllows ? 'Included in global submissions.' : 'Excluded for this target.') : 'Global submission is off.'} Mode and cycle limit come from global settings.</BodyShort>
          : <><Select size="small" label="GitHub submission type" value={settings.advisory_mode} disabled={busy} onChange={e => save('advisory_mode', e.target.value)}>
            <option value="report">Private report</option><option value="advisory">Draft security advisory</option></Select>
            <Checkbox checked={settings.advisory_dry_run} disabled={busy} onChange={e => {if (e.target.checked || confirm('Allow real GitHub submissions if an automatic cycle runs?')) save('advisory_dry_run', e.target.checked);}}>Preview only (dry run)</Checkbox>
            <Select size="small" label="Maximum advisories per cycle" value={settings.max_advisories_per_cycle} disabled={busy} onChange={e => save('max_advisories_per_cycle', Number(e.target.value))}>
              {Array.from({length:10}, (_, i) => <option key={i+1}>{i+1}</option>)}</Select></>}
        </div></section>;
    })}</div>
    {repo && <div><Button type="button" size="small" variant="secondary" disabled={busy} onClick={() => save('inherit_reporting', true)}>Match global reporting selection</Button></div>}
    {error && <BodyShort role="alert">Change not saved. Check the saved settings and keep at least one phase selected.</BodyShort>}
  </div>;
}
