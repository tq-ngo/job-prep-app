import type { NewsArticle } from "@/lib/api";
import { fetchServerSeed } from "@/lib/server-api";
import NewsFeed from "./NewsFeed";

/**
 * Server component, like /jobs: seeds the first render with today's articles
 * using the caller's cookies and `cache: "no-store"`.
 */
export default async function NewsPage() {
  const { data: initialData, updatedAt: initialDataUpdatedAt } =
    await fetchServerSeed<NewsArticle[]>("/api/v1/news/");
  return <NewsFeed initialData={initialData} initialDataUpdatedAt={initialDataUpdatedAt} />;
}
