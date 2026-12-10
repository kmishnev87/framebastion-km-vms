import "./globals.css";
import { I18nProvider } from "../lib/i18n";
import AuthSessionBoundary from "../components/AuthSessionBoundary";

export const metadata = {
  title: "KM VMS",
  description: "Система видеонаблюдения",
  icons: {
    icon: { url: "/assets/icons/ui/kmvms-tab.svg", type: "image/svg+xml", sizes: "any" },
  },
};

export default function RootLayout({ children }) {
  return (
    <html lang="ru">
      <body>
        <I18nProvider><AuthSessionBoundary>{children}</AuthSessionBoundary></I18nProvider>
      </body>
    </html>
  );
}
