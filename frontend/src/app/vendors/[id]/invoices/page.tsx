'use client';

import React, { useEffect, useState } from 'react';
import { useParams, useRouter } from 'next/navigation';
import { Document } from '@/types';
import { useApi } from '@/lib/api';
import { toVendorDocument } from '@/lib/vendorDocuments';
import { DocumentList } from '@/components/vendors/DocumentList';

export default function VendorInvoicesPage() {
  const params = useParams();
  const router = useRouter();
  const vendorId = params.id as string;
  const api = useApi();
  const [invoices, setInvoices] = useState<Document[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    setLoading(true);
    api.documents.listByVendor(vendorId)
      .then((rows) => {
        if (active) setInvoices(rows.map(toVendorDocument).filter((document) => document.documentType === 'invoice'));
      })
      .catch((caught) => {
        if (active) setError(caught instanceof Error ? caught.message : 'Unable to load vendor invoice files.');
      })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [api, vendorId]);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
      <h2 style={{ fontSize: '20px', fontWeight: 700, color: 'var(--text-primary)' }}>
        Invoice files ({invoices.length})
      </h2>
      {error && <p role="alert" style={{ color: 'var(--color-danger)' }}>{error}</p>}
      <DocumentList
        documents={invoices}
        isLoading={loading}
        onView={(document) => router.push(`/documents/${document.id}`)}
      />
    </div>
  );
}
