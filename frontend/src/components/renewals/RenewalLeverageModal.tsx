'use client';

import React, { useState } from 'react';
import { useApi } from '@/lib/api';
import { useToast } from '@/contexts/ToastContext';
import { UpcomingRenewal } from '@/types';
import styles from './RenewalLeverageModal.module.css';
import { RenewalEvidence } from './RenewalEvidence';

interface Props {
  renewal: UpcomingRenewal | null;
  isOpen: boolean;
  onClose: () => void;
  onLaunchRenewalAgent: (renewal: UpcomingRenewal) => void;
}

const money = (value: number | string | null | undefined) => {
  const number = Number(value);
  return value == null || !Number.isFinite(number) ? 'Not available' : new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(number);
};

/** Show a selected renewal, its evidence and negotiation questions. */
export function RenewalLeverageModal({ renewal, isOpen, onClose, onLaunchRenewalAgent }: Props) {
  const api = useApi();
  const { notify } = useToast();
  const [reminding, setReminding] = useState(false);
  const [reminder, setReminder] = useState('');
  if (!isOpen || !renewal) return null;

  const schedule = async () => {
    setReminding(true);
    try {
      const result = await api.negotiation.createReminder({ contract_id: renewal.contractId, vendor_id: renewal.vendorId, remind_days_before_notice: 14 });
      setReminder(result.remind_date);
      notify.success('Reminder scheduled', `Reminder date: ${result.remind_date}`);
    } catch (error) { notify.error('Reminder failed', error instanceof Error ? error.message : 'Please try again.'); }
    finally { setReminding(false); }
  };

  return (
    <div className={styles.backdrop} onClick={onClose}>
      <div className={styles.dialog} role="dialog" aria-modal="true" aria-labelledby="renewal-title" onClick={(event) => event.stopPropagation()} onKeyDown={(event) => { if (event.key === 'Escape') onClose(); }}>
        <header className={styles.header}>
          <div><span className={styles.eyebrow}>RENEWAL PREPARATION</span><h2 id="renewal-title">{renewal.vendorName}</h2><p>{renewal.productName} · {renewal.contractNumber}</p></div>
          <button className={styles.close} onClick={onClose} aria-label="Close renewal preparation">×</button>
        </header>
        <div className={styles.body}>
          <div className={styles.metrics}>
            <Metric label="Annual spend" value={money(renewal.annualSpend)} detail={renewal.spendYoYPct == null ? 'Year-over-year change unavailable' : `${renewal.spendYoYPct}% year over year`} />
            <Metric label="Renewal" value={renewal.renewalDate} detail={`${renewal.daysUntilRenewal} days until renewal`} />
            <Metric label="Notice deadline" value={renewal.noticeDeadlineDate ?? 'Not available'} detail={renewal.daysUntilNoticeDeadline == null ? 'Verify notice terms' : renewal.daysUntilNoticeDeadline < 0 ? 'Deadline passed — confirm options' : `${renewal.daysUntilNoticeDeadline} days remaining`} />
            <Metric label="Utilization" value={renewal.utilizationPct == null ? 'Not available' : `${renewal.utilizationPct}%`} detail="Vendor-wide telemetry" />
          </div>
          <p className={styles.note}>Review the underlying records and verify the scope of vendor-wide usage before making a commitment.</p>
          <div className={styles.columns}>
            <div className={styles.main}>
              <section className={styles.card}><div className={styles.sectionHead}><div><span className={styles.eyebrow}>COMMERCIAL CONTEXT</span><h3>Renewal overview</h3></div><span className={styles.tag}>{renewal.autoRenew ? 'Auto-renew' : 'Manual renewal'}</span></div>
                <p className={styles.muted}>{renewal.noticePeriodDays == null ? 'Notice period unavailable' : `${renewal.noticePeriodDays}-day notice period`} · {renewal.assignedOwner}</p>
                {renewal.keyLeveragePoints.length > 0 ? <ul className={styles.list}>{renewal.keyLeveragePoints.map((item, i) => <li key={i}>{item}</li>)}</ul> : <p className={styles.muted}>No timeline observations returned.</p>}
                {renewal.autoRenew && renewal.daysUntilNoticeDeadline != null && <div className={styles.reminder}><span>{reminder ? `Reminder scheduled for ${reminder}` : 'Keep the notice deadline on your radar.'}</span><button className={styles.secondary} onClick={schedule} disabled={reminding || !!reminder || renewal.daysUntilNoticeDeadline <= 14}>{reminding ? 'Scheduling…' : reminder ? 'Scheduled' : 'Remind me 14 days before'}</button></div>}
                {renewal.autoRenew && renewal.daysUntilNoticeDeadline != null && renewal.daysUntilNoticeDeadline <= 14 && !reminder && <p className={styles.muted}>The 14-day reminder date has passed. Review the notice deadline now.</p>}
              </section>
              <RenewalEvidence renewal={renewal} />
              <section className={styles.card}><span className={styles.eyebrow}>NEGOTIATION CHECKLIST</span><h3>Questions to take into negotiation</h3><ul className={styles.list}><li>Can unused capacity be reduced or reassigned at renewal?</li><li>What limits apply to price increases and future true-ups?</li><li>Can outstanding invoice discrepancies be resolved before signing?</li><li>What alternatives and transition costs should the business validate?</li></ul><p className={styles.muted}>These are questions for review, not confirmed contractual rights. Use the source documents and Ask AI to investigate.</p></section>
            </div>
            <aside className={styles.aside}><section className={styles.card}><h3>Continue the investigation</h3><p className={styles.muted}>Ask the copilot follow-up questions about this renewal.</p><button className={styles.secondary} onClick={() => onLaunchRenewalAgent(renewal)}>Open Ask AI →</button></section></aside>
          </div>
        </div>
      </div>
    </div>
  );
}

function Metric({ label, value, detail }: { label: string; value: string; detail: string }) {
  return <div className={styles.metric}><span>{label}</span><strong>{value}</strong><small>{detail}</small></div>;
}
