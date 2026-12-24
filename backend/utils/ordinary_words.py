"""Words that are also company names or tickers (utils/company_match.py asks for more evidence before it accepts
one). Generated 2026-12-24 from the first words and tickers of US-listed companies that are common English words, less
brands that are only ever the company (Apple, Oracle, Intel ...). Edit by hand: one lower-case word per entry."""

ORDINARY_NAME_WORDS = frozenset("""
aberdeen able academy ace achieve acres adaptive advance advanced advantage affiliated affirm agility agree air
alaska albany alexandria align alignment all alliance allied allison ally alpha alpine alps alto amber ambitions
amc america american ames analog angel apa apartment apex api apollo applied aqua arbor arch archer ark arm
armour armstrong array arrive arrow arthur asa ascent asia aspen assembly associated assured atlanta atlantic
atlas auburn aura aurora australian automatic avalanche avery aware axe axis badger baird baker baldwin ball
bandwidth bank banner bark barnes barrett basel bath baxter beacon beam bel benchmark bending bentley best beta
better beyond bicycle big bill bio bit black blend blink block bloom blue boise bolt bon bone booking boost boot
boston box boyd brady brand bread bright brilliant british broadway brown brunswick btc buckle builders burke
burlington burning business butterfly cable cactus california camden camping canada canadian canary canopy
canterbury canton capital capitol cardiff cardinal cardio caring carlisle carnival carpenter carriage carrier
carter cass castle catalyst central century cgi chain champion champions change charles charter check cheer
cherry chicago china choice chord church churchill cincinnati circle citizens city clean clear click climb
clover cms coastal coca coffee cognition cohen coherent collective colony columbia columbus comfort commerce
commercial community comp compass concord concrete connect consensus consolidated constellation construction
consumer context cooper core cosmos cousins covenant cps cracker crane creative credit crescent critical cross
crown cue cumberland custom customers cvs daily dana dare darling data dave dawson decent deep definitive del
delta deluxe design designer destination deutsche devon diana digital dime dine disc diversified dna dole dollar
dolphin dominion douglas dover dow dream drilling driven duke dutch eagle east eastern eco edible edison
educational edwards elastic element elemental eli elite emerson empire employers enact encore endeavour energy
enhanced enterprise envoy equitable equity erie essential essex establishment ethan ethos euro eva eve everest
evolution expand extra extreme fair farmers farmland fate federal ferguson fidelity fifth figs figure finance
financial first fitness five flex floor flowers fluent flux focus fold foremost forge formula fort fortress
fortune forum forward fossil founder four fox franklin freedom freight frequency friedman frontier frontline
fuel full fulton fusion future gain galaxy game gaming gap garden garrett gates gemini gen general generate
generation genesis genie genius genuine geo georgia german getty gibraltar glacier glass global globe gold
golden good gorilla grab grace graham grail grand grande granite graphic gravity gray great green greene
greenland greenwich grid grocery group grove guardian guerrilla gulf hamilton hancock hang hanover happen
harmonic harmony hartford harvard hawaiian hawkins hayward health healthcare helen hello henry hercules here
heritage high highway hinge hive home honest hooker hope horace horizon host hour howard hub hudson huntington
hut icon ideal illinois illumination immersion imperial independence independent indie industrial infinity
information ing ingram innate innovation innovative insight inspire inspired installed instinct integrated
intelligent intensity inter interactive interface international intrusion intuitive investors invitation iron
isabella jack jackson jacobs jade jaguar james jasper jazz jefferson jersey jin john johnson joint jones journey
jupiter kaiser kelly kentucky key kinder kirby kite knife knot korea kraft ladder lake lam lamar lamb landmark
lantern las lattice lead lee legacy legend lemonade leonardo levi liberty life lifetime lincoln lindsay lineage
lion liquidity lite lithium live local loop lotus lucas lucky mackenzie madison magic magnum maiden main malibu
mammoth manchester manhattan mara marathon marcus marine marker marsh martin match matrix matthews maui maze
mcgraw mechanics medical mega megan merchants mercury meridian merit merlin mesa metals metropolitan miami mid
middlesex midland milestone millennium miller mind minerals mission mobile mobility modular molecular monarch
monster monte morgan mosaic mount mueller murphy mustang myers myriad nano nasdaq national natural neighborhood
neptune net neutron new news newton next nexus nice nicola nip noah noble noodles nordic norfolk north northeast
northern northwest norwegian nov nova oak odyssey office ohio oil old omega once one onto open opera opportunity
optical optimum option orange orchestra orchid oriental origin orion oscar otis otter our outdoor outlook outset
owens oxford pacific packaging palo pan papa par park parsons patrick patriot pattern pdf peabody pearson
penguin penn people peoples performance perimeter philip phillips phoenix pics ping pinnacle pioneer piper
plains planet plug poet polar pony pool pop popular porch portland post postal powell power ppl prairie
precision preferred prelude prestige prime princeton principal priority private professional profound progress
progressive prospect prosperity protagonist public pulse pure purple pursuit quad quantum quest rafael rail rain
ralph rand range ranger rank rave raymond reading ready real realty reborn red reformation regal regional
regions rein relay reliance remix renew rent repay republic research reservoir resolution resources restaurant
revelation revolution rex reynolds rhythm ribbon rich richardson richmond rio riot river robert robin rocket
rocky rogers rollins roma root ross royal royalty royce rpm rum runway rush ryan ryder safe safety saga sally
san sap saul schneider scholar science sea security select selective serve service seven shake shoe shore
shoulder shuttle sierra sight sigma silence silicon simmons simon simply simpson sinclair six sixth sky skye
skyline slate slide smart smith snail snap sol solid sonic sophia sos sound source south southern southwest sow
space spectral spectrum sphere sports spruce square standard stanley star state steel sterling steven stewart
stitch stock stoke strategic strategy stride strive structure studio suburban summit sun sunrise sunshine super
superior surf surgery tactical taiwan tandem tango tao target tat taylor team telecom telephone ten terra
terrestrial texas third thomson thor tim titan toast token tokyo toll ton top toronto tower tractor trade travel
travelers treasure tri trinity triple triumph troops trump turbo turn turning turtle tutor twenty twin twist
tyler tyson ultra under union united unity universal universe upstart upstream uranium urban usa utah vale
valley value velocity venture vera versa versus vertical via victory viking village vince viper virgin virginia
visa vision vista vita vital vivid voyager wah walker walt warner warrior washington waste waters watts wave
wells werewolf werner west western westwood wheeler wheels where white williams willis winchester wing wise
wolverine woodward work world wrap york yum zebra zoom
""".split())

ORDINARY_TICKERS = frozenset("""
aac aap abt acm acre act adam adc adi adm adp adr adv aero afl agm ago ai ain air airs aka alec all ally alp
alps alt alto amg amp anna ant apa apc api apis app apps are ares arm arr asa ash ath atom ats aura ava baba bac
bah ball bam band bark bbw bce bcs beam beat beep ben beta bill bio bird bmi bold bolt bon boom boot box brag
bro bros bst bud bull buy cake cal calm camp can caps car care carl carr cars cart cash cass cast cat cato cbc
cbt ccc ccs cent ceo cert cfo cha chad chai che chef cia cmc cms cns coco coin coke cold coll comp con coo cook
cop cor cost cpa cpi cps cpu crc crm crt csr cto cub cube cue curb cuz dal dan dar dare dash dave dea dec deck
dei din dino dis dmc dna doc docs dole doo dorm doug dow dram drs drug duo earn eat echo eco edit egan ego elf
emp eps eras eric erie esg esq etf etfs eton etsy ev ever evo evs exp expo eye fang fast fate fda fed feng fer
fig figs fins five fix flex flo flux fly foil fomc for form forty four fox fps fra fro frog fun fund fuse gaia
gain game gap gdp gel gen geo gift gil gilt gis glad glue gold golf good gpu gpus grab gran grow gsm gtx gut
guts hae hal halo has hawk hbm help here hhs hind hit hive hog hold hon hood hope hot hour howl hubs hum hun hut
ibn ice icon icu ida ifs iii ima imax imf inn ions iot ipo iron irs it itt ivf jack jan jazz jill joe kai keel
ken key keys kids kim kos kyiv lac lad lake land lark law lea leds lee len leo levi lien life lila lime lin line
link lion lite live llm lng loan loco loop lot love low luck lucy lulu lung luv lyft lynx mac main mama man mane
manu mar mara mas mask mass mat math max mays maze med meds mei mens met meta mfa mgm min mind mir mira mist
mitt mlm mmm mob mod momo morn mos move mrna msc msm mtg musa nan nand nano nat nee neo neon net new newt next
nic nice niki nmr noah nord nov now nrc nxt nyc nyse nyt odd ont onto opal opec open ora orc otis out owl owls
pac pack pal pam par para park parr path pax pay pays pcb pce pct peg pen peng penn pep pets pew phi pics pine
pins play plow plug plus poet pom pony pool por post ppc ppi ppl pre pri prof prop psa psn pta pump qoq quad
quit race rail rain ram rand rare rave real ref reg reit rely rent res rex rick rig rio riot rna road roc rock
roma root rpm rum run ryan safe sail sam san sana sang sar sata say sbs sci seat sec seed seer self sell sens
sera ses shen ship sho shoe shop sid sig silo sion siri site skin sky skye slab snap snow soc son sony sos spot
sri ssd stag ste step sti stub sui suns swag swim tac taco tact tak tal tap tara task tds team tel ten ter tex
thc tho tic til tile top toro tour town tree tri trip tron tru twin txt uber ucl unit uri usa usb vale vera vet
via vip vivo wal wash wat watt wave way well wen wes west win wing wit wolf woof wrap wtf www wynn yelp yeti you
yoy yum zeta zion zip
""".split())
