import { Document, DocumentRecord, DocumentType } from '@/types';

const DOCUMENT_TYPES = new Set<DocumentType>([
  'contract',
  'invoice',
  'purchase_order',
  'amendment',
  'vendor_policy',
  'other',
]);

/** Convert the document explorer wire shape into the vendor document view model. */
export function toVendorDocument(row: DocumentRecord): Document {
  const rawType = row.document_type === 'policy' ? 'vendor_policy' : row.document_type;
  const documentType: DocumentType = DOCUMENT_TYPES.has(rawType as DocumentType)
    ? (rawType as DocumentType)
    : 'other';

  const extractionStatus: Document['extractionStatus'] =
    row.status === 'extracted'
      ? 'completed'
      : row.status === 'review_needed'
        ? 'needs_review'
        : row.status === 'failed'
          ? 'failed'
          : row.upload_status === 'processing'
            ? 'processing'
            : 'pending';

  return {
    id: row.id,
    vendorId: row.vendor_id || '',
    documentType,
    fileName: row.filename,
    fileSize: row.size_bytes,
    mimeType: row.mime_type,
    pageCount: row.page_count ?? undefined,
    extractionStatus,
    extractionConfidence: row.extraction_confidence ?? undefined,
    storageUrl: '',
    uploadedBy: '—',
    uploadedAt: row.uploaded_at,
  };
}
