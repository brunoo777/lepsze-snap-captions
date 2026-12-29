# Lepsze Snap Captions

Dwa skrypty do DaVinci Resolve. Możesz ich używać razem albo osobno:

- **Lepsze Dzielenie Napisów** dzieli transkrypcję na bloczki według sensu zdania.
- **Lepsze Snap Captions** zamienia napisy w animowane tytuły Text+ zsynchronizowane z mową.

## Lepsze Dzielenie Napisów

Resolve potrafi uciąć napis w środku myśli. Ten skrypt kończy bloczek na kropce albo przecinku, a za długie zdania tnie przed spójnikiem, nigdy po „i”, „w” czy „że”.

1. Zrób transkrypcję w Resolve.
2. Wybierz **Workspace > Scripts > Lepsze Dzielenie Napisow**.
3. Ustaw, ile liter mieści się w linijce i ile linijek ma bloczek, potem kliknij **Podziel napisy**.

Nowe bloczki zastępują stare na tej samej osi. Na czas pracy powstaje kopia zapasowa osi. Znika, gdy wszystko się uda, a przy błędzie skrypt ją otwiera. Oś może mieć tylko jedną ścieżkę z napisami. Styl ustawiony dla całej ścieżki napisów wraca do domyślnego.

## Animacja słów

Skrypt „Lepsze Snap Captions” zamienia ścieżkę napisów w animowane tytuły Text+. Każde słowo wchodzi wtedy, gdy pada w nagraniu, a nie ze stałym opóźnieniem.

- **Tekst i podział na linijki** bierze ze ścieżki napisów w Resolve.
- **Czas każdego słowa** wyznacza z dźwięku na osi, lokalnie, za pomocą Whispera.
- **Wygląd i animację** kopiuje z wybranego tytułu Text+, który leży na osi.

## Wymagania

- macOS i DaVinci Resolve Studio (sprawdzone na wersji 21.2)
- Python 3
- `ffmpeg` i `whisper-cli`:

```bash
brew install ffmpeg whisper-cpp
```

- model Whisper w folderze `~/models`, np. `ggml-large-v3-turbo.bin` z <https://huggingface.co/ggerganov/whisper.cpp>

## Instalacja

```bash
cp "Lepsze Snap Captions.py" "Lepsze Dzielenie Napisow.py" "$HOME/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility/"
```

Oba pliki muszą leżeć w tym samym folderze, bo dzielenie korzysta z rozpoznawania mowy z pierwszego skryptu.

## Użycie animacji

1. Zrób transkrypcję w Resolve, tak żeby na osi była ścieżka napisów.
2. Połóż na osi tytuł Text+ z animacją w modyfikatorze Follower. To wzór stylu.
3. Wybierz **Workspace > Scripts > Lepsze Snap Captions**.
4. Wskaż napisy, ścieżkę z głosem i styl, potem kliknij **Generuj napisy**.

Tytuły trafiają na najniższą pustą ścieżkę wideo, nad którą nic nie leży. Jeśli takiej nie ma, skrypt dodaje nową. Skrypt nie zmienia innych klipów, tylko wyłącza widoczność ścieżki napisów, żeby tekst się nie dublował.

**Wyprzedzenie** mówi, o ile klatek wcześniej startuje animacja, żeby słowo było już widoczne w chwili, gdy pada. Jeśli słowa wydają się spóźnione, zwiększ tę liczbę.

Stary napis zostaje na ekranie, dopóki pierwsze słowo nowego nie jest wyraźnie widoczne. Dzięki temu przy zamianie napisów ekran nie jest pusty.

### Opcje

- **Preset** zapamiętuje poniższe ustawienia i język. Wpisz nazwę i kliknij **Zapisz**.
- **Wielkość liter** i **Usuń interpunkcję** zmieniają tekst tytułów, ale nie ścieżkę napisów. Znaki wewnątrz słów, np. „3,5”, zostają.
- **Wypełniaj przerwy** trzyma napis na ekranie do następnego, jeśli przerwa w transkrypcji nie jest dłuższa niż **Maksymalnie**.
- **Ważne zdania** pokazuje dwa napisy razem, jeden nad drugim (opis niżej). Domyślnie wyłączone.
- **Stop motion** daje ruch poklatkowy (opis niżej). Domyślnie wyłączony.
- **↻** wczytuje listy od nowa, także po przejściu na inną oś.

### Ważne zdania w dwóch liniach

Dwa kolejne napisy zostają razem na ekranie. Gdy wchodzi drugi, pierwszy odjeżdża lekko w górę, a drugi w dół. Do wyboru:

- **Bez wyróżniania**,
- **Tylko pierwsze zdanie**, czyli początek nagrania,
- **Pierwsze i końce zdań**, czyli także dwa ostatnie napisy każdego zdania, bo tam zwykle pada puenta.

Opcja działa przy generowaniu. Przycisk **Ułóż ważne zdania w obecnych napisach** robi to samo na gotowych napisach, bez zmiany ich tekstu i wyglądu. Końce zdań skrypt poznaje po interpunkcji w tytułach i na ścieżce napisów. Własny animowany węzeł Transform w takiej parze zostaje zastąpiony.

Drugi napis z pary trafia na wyższą ścieżkę. Ruch to zwykły węzeł Transform o nazwie `UkladRuch`, więc można go poprawić na stronie Fusion.

### Stop motion

Napis stoi przez kilka klatek i przeskakuje, a przy każdym przeskoku lekko drga i się przechyla. Są trzy siły: **Delikatny** (15 obrazów na sekundę), **Klasyczny** (10) i **Mocny** (7,5).

Opcja działa przy generowaniu. Przycisk **Ustaw stop motion** włącza, zmienia albo wyłącza efekt w zaznaczonych tytułach, a gdy nic nie zaznaczysz, we wszystkich wygenerowanych napisach. Możesz też ustawić go raz na tytule wzorcowym: napisy wygenerowane z tego stylu go przejmą. Na stronie Fusion to dwa węzły przed wyjściem: `StopKlatki` i `StopDrganie`.

### Wygląd wszystkich napisów naraz

Czcionkę, kolor i rozmiar zmienisz w Inspectorze po zaznaczeniu wielu napisów.

Strona Fusion otwiera tylko jeden klip naraz, dlatego efekty takie jak Soft Glow czy Drop Shadow przenosi skrypt:

1. Ustaw głowicę na jednym z wygenerowanych napisów i dodaj efekty na stronie Fusion.
2. Zostaw na nim głowicę i kliknij **Przenieś wygląd i efekty na wszystkie napisy**.

Pozostałe wygenerowane napisy dostają całą kompozycję tego napisu. Zachowują swój tekst i czas wejścia słów, ale tracą własne zmiany wyglądu.

## Jak to działa

Follower ma jeden wspólny Delay liczony na znak. Skrypt ustawia go na bardzo dużą wartość, więc każde słowo czyta krzywe animacji z własnego odcinka czasu. W każdym odcinku leży kopia oryginalnej animacji, przesunięta na moment wejścia tego słowa.

Po wczytaniu animacji Resolve gubi powiązanie tytułu z Inspectorem. Dlatego na koniec skrypt pakuje napisy do klipu złożonego i od razu rozpakowuje go w miejscu. Napisy powstają wtedy od nowa z tych samych danych i dają się edytować.

## Ograniczenia

- Klipy audio ze zmienioną prędkością i compound clipy trzeba najpierw wyrenderować do pliku.
- Skrypt czyta pierwszą ścieżkę audio każdego pliku.
- Głośna muzyka na ścieżce z głosem pogarsza dokładność.
- Przy zlanych słowach początek może się różnić o kilka klatek.

## Testy

Nie wymagają uruchomionego Resolve:

```bash
python3 -m unittest discover tests -v
```
