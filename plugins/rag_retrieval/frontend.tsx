import React from 'react';
import { Space, Tag, Typography } from 'antd';

interface RagMetaProps {
  value: unknown;
  fieldName: string;
}

const VISIBILITY_META: Record<string, { label: string; color: string }> = {
  inherit: { label: 'Inherit', color: 'default' },
  public: { label: 'Public', color: 'green' },
  private: { label: 'Private', color: 'red' },
};

const RagRetrievalField: React.FC<RagMetaProps> = ({ value, fieldName }) => {
  if (fieldName === 'rag_visibility') {
    const key = String(value || 'inherit').toLowerCase();
    const meta = VISIBILITY_META[key] ?? VISIBILITY_META.inherit;
    return <Tag color={meta.color}>{meta.label}</Tag>;
  }
  if (fieldName === 'rag_domains' && Array.isArray(value) && value.length > 0) {
    return (
      <Space wrap size={4}>
        {value.map((domain) => (
          <Tag key={String(domain)} color="blue">
            {String(domain)}
          </Tag>
        ))}
      </Space>
    );
  }
  return <Typography.Text type="secondary">—</Typography.Text>;
};

export default RagRetrievalField;
