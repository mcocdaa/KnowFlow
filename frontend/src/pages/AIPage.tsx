import { useState } from 'react';
import { Alert, Button, Flex, Input, Space, Table, Tabs, Tag, Typography } from 'antd';
import type { TableColumnsType } from 'antd';
import { RobotOutlined, TagsOutlined } from '@ant-design/icons';
import { Link } from 'react-router';
import StatePlaceholder from '../components/common/StatePlaceholder';
import { useAI, AI_CORPUS_SIZE } from '../hooks/useAI';
import { useI18n } from '../i18n';
import type { KnowledgeItem } from '../types';

interface TagRow {
  id: string;
  name: string;
  tags: string[];
}

const AIPage = () => {
  const { loading, error, corpus, searchResults, tagResults, semanticSearch, autoTag } = useAI();
  const { t } = useI18n();
  const [query, setQuery] = useState('');

  const searchColumns: TableColumnsType<KnowledgeItem> = [
    {
      title: t('匹配记录', 'Matched Item'),
      dataIndex: 'name',
      render: (value: string, record: KnowledgeItem) => (
        <Flex vertical gap={4} style={{ minWidth: 0 }}>
          <Space size={8} wrap>
            <Link to={`/library?q=${encodeURIComponent(value)}`}>{value ? t(value) : t('未命名', 'Untitled')}</Link>
            {record.ragMatch?.heading_path ? (
              <Tag bordered={false}>{record.ragMatch.heading_path}</Tag>
            ) : null}
          </Space>
          {record.ragMatch?.snippet ? (
            <Typography.Paragraph
              type="secondary"
              ellipsis={{ rows: 2 }}
              style={{ marginBottom: 0, fontSize: 13 }}
            >
              {record.ragMatch.snippet}
            </Typography.Paragraph>
          ) : null}
        </Flex>
      ),
    },
    {
      title: t('相关度', 'Relevance'),
      key: 'relevance',
      width: 110,
      align: 'right',
      render: (_: unknown, record: KnowledgeItem) =>
        record.ragMatch ? (
          <Tag color="blue" style={{ fontVariantNumeric: 'tabular-nums', marginInlineEnd: 0 }}>
            {Math.round(record.ragMatch.score * 100)}%
          </Tag>
        ) : (
          <Typography.Text type="secondary">—</Typography.Text>
        ),
    },
  ];

  const nameById = new Map((corpus?.items ?? []).map((item) => [item.id, item.name]));

  const tagColumns: TableColumnsType<TagRow> = [
    {
      title: t('记录', 'Item'),
      dataIndex: 'name',
      width: 360,
      render: (value: string) => t(value),
    },
    {
      title: t('生成的标签', 'Generated Tags'),
      dataIndex: 'tags',
      render: (tags: string[]) => (
        <Space wrap size={4}>
          {tags.map((tag) => (
            <Tag key={tag} color="blue">
              {t(tag)}
            </Tag>
          ))}
        </Space>
      ),
    },
  ];

  const tagRows: TagRow[] = tagResults
    ? Object.entries(tagResults).map(([id, tags]) => ({
        id,
        name: nameById.get(id) ?? id,
        tags,
      }))
    : [];

  return (
    <Flex vertical gap={16}>
      <Typography.Title level={3} style={{ margin: 0 }}>
        {t('AI 助手', 'AI Assistant')}
      </Typography.Title>

      {error ? <Alert type="error" showIcon message={t(error)} /> : null}

      <Tabs
        items={[
          {
            key: 'search',
            label: t('语义检索', 'Semantic Search'),
            children: (
              <Flex vertical gap={12}>
                <Space.Compact style={{ width: '100%', maxWidth: 640 }}>
                  <Input
                    value={query}
                    placeholder={t('用自然语言描述你想找的内容，例如：和部署相关的文档', 'Describe what you are looking for in natural language, e.g., deployment docs...')}
                    onChange={(event) => setQuery(event.target.value)}
                    onPressEnter={(event) => {
                      if (!event.nativeEvent.isComposing && query.trim()) void semanticSearch(query.trim());
                    }}
                  />
                  <Button
                    type="primary"
                    icon={<RobotOutlined />}
                    loading={loading}
                    onClick={() => {
                      if (query.trim()) void semanticSearch(query.trim());
                    }}
                  >
                    {t('检索', 'Search')}
                  </Button>
                </Space.Compact>

                {searchResults.length > 0 ? (
                  <Table<KnowledgeItem>
                    rowKey="id"
                    size="middle"
                    columns={searchColumns}
                    dataSource={searchResults}
                    pagination={false}
                  />
                ) : (
                  <StatePlaceholder variant="empty" description={t('输入问题开始语义检索', 'Enter a query to start semantic search')} />
                )}
              </Flex>
            ),
          },
          {
            key: 'tag',
            label: t('自动打标签', 'Auto Tagging'),
            children: (
              <Flex vertical gap={12}>
                <Space>
                  <Button
                    type="primary"
                    icon={<TagsOutlined />}
                    loading={loading}
                    onClick={() => void autoTag()}
                  >
                    {t('开始打标签', 'Generate Tags')}
                  </Button>
                  <Typography.Text type="secondary">
                    {t(
                      `为最近 ${AI_CORPUS_SIZE} 条知识记录智能生成中文分类标签并自动保存。`,
                      `Automatically generate and save classification tags for the latest ${AI_CORPUS_SIZE} items.`,
                    )}
                  </Typography.Text>
                </Space>

                {tagRows.length > 0 ? (
                  <Table<TagRow>
                    rowKey="id"
                    size="middle"
                    columns={tagColumns}
                    dataSource={tagRows}
                    pagination={false}
                  />
                ) : (
                  <StatePlaceholder variant="empty" description={t('点击开始打标签', 'Click Generate Tags to start auto-tagging')} />
                )}
              </Flex>
            ),
          },
        ]}
      />
    </Flex>
  );
};

export default AIPage;
