'use client';

import React, { useState, useEffect } from 'react';
import { useParams, useRouter } from 'next/navigation';
import Link from 'next/link';
import { Vendor, Contract, Document, DocumentType, VendorContractLine } from '@/types';
import { useApi } from '@/lib/api';
import { VendorHeader } from '@/components/vendors/VendorHeader';
import { TabNavigation, createVendorTabs, TabConfig } from '@/components/vendors/TabNavigation';
import { ContractTable } from '@/components/vendors/ContractTable';
import { TransactionTable } from '@/components/vendors/TransactionTable';
import { DocumentList } from '@/components/vendors/DocumentList';
import { toVendorDocument } from '@/lib/vendorDocuments';

function toContract(row: VendorContractLine): Contract {
  const units: Record<string, Contract['unitOfMeasurement']> = {
    user: 'per_user', seat: 'per_seat', month: 'per_month', year: 'per_year',
    usage: 'usage_based', flat: 'flat',
  };
  return {
    id: row.id,
    contractId: row.contract_id,
    vendorId: row.vendor_id,
    product: row.product,
    unitPrice: Number(row.unit_price),
    currency: row.currency,
    unitOfMeasurement: units[(row.uom || '').toLowerCase()] || 'flat',
    quantity: row.quantity === null ? undefined : Number(row.quantity),
    effectiveFrom: row.effective_from,
    effectiveTo: row.effective_to || undefined,
    version: row.version,
    amendmentOfId: row.amendment_of_id || undefined,
    status: row.status === 'active' ? 'active' : 'expired',
    paymentTerms: row.payment_terms || undefined,
    priceEscalation: row.price_escalation === null ? undefined : Number(row.price_escalation),
    renewalDate: row.renewal_date || undefined,
    autoRenewal: row.auto_renewal ?? undefined,
    noticePeriodDays: row.notice_period_days ?? undefined,
    pdfUrl: row.source_upload_id ? `/documents/${row.source_upload_id}` : undefined,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
  };
}

const DOCUMENT_FILTERS: Array<{ value: 'all' | DocumentType; label: string }> = [
  { value: 'all', label: 'All files' },
  { value: 'contract', label: 'Contracts' },
  { value: 'invoice', label: 'Invoices' },
  { value: 'purchase_order', label: 'Purchase orders' },
  { value: 'amendment', label: 'Amendments' },
  { value: 'vendor_policy', label: 'Policies' },
  { value: 'other', label: 'Other' },
];

export default function VendorDetailPage() {
  const params = useParams();
  const vendorId = params.id as string;
  const api = useApi();
  const router = useRouter();

  const [vendor, setVendor] = useState<Vendor | null>(null);
  const [contracts, setContracts] = useState<Contract[]>([]);
  const [contractsLoading, setContractsLoading] = useState(true);
  const [documents, setDocuments] = useState<Document[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [documentsLoading, setDocumentsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [documentFilter, setDocumentFilter] = useState<'all' | DocumentType>('all');
  const [activeTab, setActiveTab] = useState<'overview' | 'contracts' | 'invoices' | 'transactions' | 'documents'>('overview');

  useEffect(() => {
    let active = true;
    setError(null);
    setIsLoading(true);
    api.vendors.get(vendorId)
      .then((data) => { if (active) setVendor(data); })
      .catch((err) => {
        if (!active) return;
        setError(err instanceof Error ? err.message : 'Could not load vendor.');
      })
      .finally(() => { if (active) setIsLoading(false); });

    setDocumentsLoading(true);
    api.documents.listByVendor(vendorId)
      .then((rows) => { if (active) setDocuments(rows.map(toVendorDocument)); })
      .catch((err) => {
        if (!active) return;
        setError(err instanceof Error ? err.message : 'Could not load vendor documents.');
      })
      .finally(() => { if (active) setDocumentsLoading(false); });

    setContractsLoading(true);
    api.contracts.listByVendor(vendorId)
      .then((rows) => { if (active) setContracts(rows.map(toContract)); })
      .catch((err) => {
        if (!active) return;
        setError(err instanceof Error ? err.message : 'Could not load vendor contracts.');
      })
      .finally(() => { if (active) setContractsLoading(false); });

    return () => { active = false; };
  }, [vendorId, api]);

  if (isLoading) {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: '24px' }}>
        <div style={{ height: '40px', background: 'var(--bg-surface-tint)', borderRadius: 'var(--radius-md)', animation: 'pulse 1.5s ease-in-out infinite', width: '300px' }} />
        <div style={{ height: '200px', background: 'var(--bg-surface-tint)', borderRadius: 'var(--radius-lg)', animation: 'pulse 1.5s ease-in-out infinite' }} />
      </div>
    );
  }

  if (!vendor) {
    return (
      <div style={{ textAlign: 'center', padding: '48px 24px', color: 'var(--text-muted)' }}>
        {error && <p role="alert" style={{ color: 'var(--color-danger)', marginBottom: 12 }}>{error}</p>}
        <div style={{ fontSize: '48px', marginBottom: '16px' }}>🔍</div>
        <h2 style={{ fontSize: '20px', fontWeight: 700, color: 'var(--text-primary)', marginBottom: '8px' }}>Vendor not found</h2>
        <p style={{ fontSize: '13px' }}>The vendor you&apos;re looking for doesn&apos;t exist or has been removed.</p>
        <Link href="/vendors" style={{ display: 'inline-flex', alignItems: 'center', gap: '8px', marginTop: '16px', padding: '10px 16px', borderRadius: 'var(--radius-md)', backgroundColor: 'var(--color-brand)', color: '#FFFFFF', fontSize: '13px', fontWeight: 600 }}>
          &larr; Back to Vendors
        </Link>
      </div>
    );
  }

  const invoiceDocuments = documents.filter((document) => document.documentType === 'invoice');
  const contractDocuments = documents.filter((document) =>
    document.documentType === 'contract' || document.documentType === 'amendment'
  );
  const onViewDocument = (doc: Document) => router.push(`/documents/${doc.id}`);

  const tabs = createVendorTabs(vendorId, {
    contracts: new Set(contracts.map((contract) => contract.contractId)).size,
    invoices: invoiceDocuments.length,
    documents: documents.length,
  });
  const visibleDocuments = documentFilter === 'all'
    ? documents
    : documents.filter((document) => document.documentType === documentFilter);

  const renderTabContent = () => {
    switch (activeTab) {
      case 'overview':
        return (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(280px, 1fr))', gap: '16px' }}>
              <div style={{ backgroundColor: 'var(--bg-surface)', borderRadius: 'var(--radius-lg)', border: '1px solid var(--border-subtle)', padding: '20px' }}>
                <div style={{ fontSize: '11px', fontWeight: 600, color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.08em', marginBottom: '8px' }}>Total Contract Value</div>
                <div style={{ fontSize: '24px', fontWeight: 800, color: 'var(--color-brand)' }}>
                  ${contracts.reduce((sum, c) => sum + (c.unitPrice * (c.quantity || 1)), 0).toLocaleString()}
                </div>
              </div>
              <div style={{ backgroundColor: 'var(--bg-surface)', borderRadius: 'var(--radius-lg)', border: '1px solid var(--border-subtle)', padding: '20px' }}>
                <div style={{ fontSize: '11px', fontWeight: 600, color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.08em', marginBottom: '8px' }}>Invoice Files</div>
                <div style={{ fontSize: '24px', fontWeight: 800, color: 'var(--color-warning)' }}>
                  {invoiceDocuments.length} invoice file{invoiceDocuments.length === 1 ? '' : 's'}
                </div>
              </div>
              <div style={{ backgroundColor: 'var(--bg-surface)', borderRadius: 'var(--radius-lg)', border: '1px solid var(--border-subtle)', padding: '20px' }}>
                <div style={{ fontSize: '11px', fontWeight: 600, color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.08em', marginBottom: '8px' }}>Annual Spend</div>
                <div style={{ fontSize: '24px', fontWeight: 800, color: 'var(--text-primary)' }}>
                  {vendor.annualSpend.toLocaleString()} {vendor.currency}
                </div>
              </div>
              <div style={{ backgroundColor: 'var(--bg-surface)', borderRadius: 'var(--radius-lg)', border: '1px solid var(--border-subtle)', padding: '20px' }}>
                <div style={{ fontSize: '11px', fontWeight: 600, color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.08em', marginBottom: '8px' }}>Documents</div>
                <div style={{ fontSize: '24px', fontWeight: 800, color: 'var(--text-primary)' }}>
                  {documents.length}
                </div>
              </div>
            </div>

            <div style={{ backgroundColor: 'var(--bg-surface)', borderRadius: 'var(--radius-lg)', border: '1px solid var(--border-subtle)', padding: '24px' }}>
              <h3 style={{ fontSize: '16px', fontWeight: 700, color: 'var(--text-primary)', marginBottom: '16px' }}>Quick Actions</h3>
              <div style={{ display: 'flex', gap: '12px', flexWrap: 'wrap' }}>
                <button onClick={() => setActiveTab('contracts')} style={{ padding: '10px 16px', borderRadius: 'var(--radius-md)', backgroundColor: 'var(--bg-surface-tint)', color: 'var(--color-brand)', fontSize: '13px', fontWeight: 600, border: 'none', cursor: 'pointer' }}>View All Contracts</button>
                <button onClick={() => setActiveTab('invoices')} style={{ padding: '10px 16px', borderRadius: 'var(--radius-md)', backgroundColor: 'var(--bg-surface-tint)', color: 'var(--color-brand)', fontSize: '13px', fontWeight: 600, border: 'none', cursor: 'pointer' }}>View All Invoices</button>
                <button onClick={() => setActiveTab('documents')} style={{ padding: '10px 16px', borderRadius: 'var(--radius-md)', backgroundColor: 'var(--bg-surface-tint)', color: 'var(--color-brand)', fontSize: '13px', fontWeight: 600, border: 'none', cursor: 'pointer' }}>Manage Documents</button>
              </div>
            </div>
          </div>
        );
      case 'contracts':
        if (contractsLoading) return <ContractTable contracts={[]} isLoading />;
        return contracts.length > 0 ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
            <ContractTable contracts={contracts} isLoading={false} />
            {contractDocuments.length > 0 && (
              <section style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                <h2 style={{ margin: 0, fontSize: 18, color: 'var(--text-primary)' }}>Source contract files</h2>
                <DocumentList documents={contractDocuments} onView={onViewDocument} />
              </section>
            )}
          </div>
        ) : contractDocuments.length > 0 ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <h2 style={{ margin: 0, fontSize: 18, color: 'var(--text-primary)' }}>Contract files</h2>
            <DocumentList documents={contractDocuments} onView={onViewDocument} />
          </div>
        ) : <ContractTable contracts={contracts} isLoading={false} />;
      case 'invoices':
        return (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
            <h2 style={{ margin: 0, fontSize: 18, color: 'var(--text-primary)' }}>Invoice files ({invoiceDocuments.length})</h2>
            <DocumentList documents={invoiceDocuments} isLoading={documentsLoading} onView={onViewDocument} />
          </div>
        );
      case 'transactions':
        return <TransactionTable transactions={[]} isLoading={false} />;
      case 'documents':
        return (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
            <div role="tablist" aria-label="Filter documents by type" style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
              {DOCUMENT_FILTERS.map((filter) => {
                const selected = documentFilter === filter.value;
                const count = filter.value === 'all'
                  ? documents.length
                  : documents.filter((document) => document.documentType === filter.value).length;
                return (
                  <button
                    key={filter.value}
                    type="button"
                    role="tab"
                    aria-selected={selected}
                    onClick={() => setDocumentFilter(filter.value)}
                    style={{
                      padding: '8px 12px', borderRadius: 'var(--radius-full)',
                      border: `1px solid ${selected ? 'var(--color-brand)' : 'var(--border-subtle)'}`,
                      background: selected ? 'var(--color-brand-subtle)' : 'var(--bg-surface)',
                      color: selected ? 'var(--color-brand)' : 'var(--text-secondary)',
                      fontSize: 12, fontWeight: 600, cursor: 'pointer',
                    }}
                  >{filter.label} ({count})</button>
                );
              })}
            </div>
            {error && <p role="alert" style={{ color: 'var(--color-danger)' }}>{error}</p>}
            <DocumentList documents={visibleDocuments} isLoading={documentsLoading} onView={onViewDocument} />
          </div>
        );
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '24px' }}>
      {error && <p role="alert" style={{ color: 'var(--color-danger)' }}>{error}</p>}
      <VendorHeader
        vendor={vendor}
        onEdit={() => router.push(`/vendors/${vendorId}/edit`)}
        onUploadDocument={() => setActiveTab('documents')}
      />

      <TabNavigation tabs={tabs} vendorId={vendorId} activeTab={activeTab} onTabChange={setActiveTab as (tabKey: TabConfig['key']) => void} />

      <div style={{ animation: 'fadeIn var(--transition-normal) ease-out' }}>
        {renderTabContent()}
      </div>

      <style jsx>{`
        @keyframes fadeIn {
          from { opacity: 0; transform: translateY(4px); }
          to { opacity: 1; transform: translateY(0); }
        }
      `}</style>
    </div>
  );
}