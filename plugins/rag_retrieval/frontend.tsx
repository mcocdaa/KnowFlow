import React from 'react';
import { Space, Tag, Typography } from 'antd';
import type { PluginComponentProps } from '../../frontend/src/plugins/loader';
import { useI18n } from '../../frontend/src/i18n';

const VISIBILITY_META: Record<string, { zh: string; en: string; color: string }> = {
  inherit: { zh: '跟随分类', en: 'Inherit', color: 'default' },
  public: { zh: '公开检索', en: 'Public', color: 'green' },
  private: { zh: '禁止外检', en: 'Private', color: 'red' },
};

const RagRetrievalField: React.FC<PluginComponentProps> = ({ value, keyDefinition }) => {
  const { locale } = useI18n();
  if (keyDefinition.name === 'rag_visibility') {
    const key = String(value || 'inherit').toLowerCase();
    const meta = VISIBILITY_META[key] ?? VISIBILITY_META.private;
    return <Tag color={meta.color}>{locale === 'zh' ? meta.zh : meta.en}</Tag>;
  }
  if (keyDefinition.name === 'rag_domains' && Array.isArray(value) && value.length > 0) {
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
